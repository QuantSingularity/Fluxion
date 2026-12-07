"""End-to-end tests of the blockchain service against a real EVM.

The tests start a local ``anvil`` node, deploy the protocol contracts from the
Foundry build output, and drive ``BlockchainService`` against them. They are
skipped unless the ``anvil`` binary is on PATH and ``forge build`` has been run:

    cd code/blockchain && forge build
    cd ../backend && pytest tests/integration/test_blockchain_evm.py

Set ``FLUXION_BLOCKCHAIN_OUT`` to use a build directory elsewhere.
"""

import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from api.routes import blockchain as chain_routes
from api.routes import markets as market_routes
from app.main import app
from config.settings import BlockchainSettings
from services.auth.jwt_service import JWTService
from services.blockchain import (
    BlockchainConfigError,
    BlockchainInputError,
    BlockchainNotFoundError,
    BlockchainRevertError,
    BlockchainService,
)
from web3 import HTTPProvider, Web3

ANVIL = shutil.which("anvil")
FORGE_OUT = Path(
    os.getenv("FLUXION_BLOCKCHAIN_OUT")
    or Path(__file__).resolve().parents[3] / "blockchain" / "out"
)
REQUIRED_ARTIFACTS = (
    "SyntheticAssetFactory.sol",
    "LiquidityPoolManager.sol",
    "SyntheticLiquidationEngine.sol",
    "FluxionGovernanceToken.sol",
    "MockERC20.sol",
    "MockAggregatorV3.sol",
)

pytestmark = pytest.mark.skipif(
    not ANVIL or not all((FORGE_OUT / name).is_dir() for name in REQUIRED_ARTIFACTS),
    reason="needs the anvil binary and a forge build (cd code/blockchain && forge build)",
)

# First default anvil account; it deploys the protocol and acts as the operator.
OPERATOR_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
LINK_POINTER = "0xC89bD4E1632D3A43CB03AAAd5262cbe4038Bc571"
ZERO = "0x" + "00" * 20
E18 = 10**18


def _artifact(source: str, name: str) -> dict:
    return json.loads((FORGE_OUT / source / f"{name}.json").read_text())


def _deploy(w3: Web3, source: str, name: str, *args):
    artifact = _artifact(source, name)
    factory = w3.eth.contract(
        abi=artifact["abi"], bytecode=artifact["bytecode"]["object"]
    )
    tx_hash = factory.constructor(*args).transact({"from": w3.eth.accounts[0]})
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash)
    assert receipt["status"] == 1, f"deploying {name} failed"
    return w3.eth.contract(address=receipt["contractAddress"], abi=artifact["abi"])


def _send(w3: Web3, function, sender: str):
    receipt = w3.eth.wait_for_transaction_receipt(function.transact({"from": sender}))
    assert receipt["status"] == 1
    return receipt


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def chain():
    """Start anvil, deploy the protocol, and open sample positions."""
    port = _free_port()
    node = subprocess.Popen(
        [ANVIL, "--port", str(port), "--chain-id", "31337", "--silent"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    w3 = Web3(HTTPProvider(url))
    try:
        deadline = time.time() + 30
        while not w3.is_connected():
            assert time.time() < deadline, "anvil did not start"
            time.sleep(0.2)
        deployer, alice = w3.eth.accounts[0], w3.eth.accounts[1]

        # The factory's Chainlink client resolves LINK through a pointer
        # contract that exists on public networks but not on a bare chain.
        link = _deploy(w3, "MockERC20.sol", "MockERC20", "Chainlink", "LINK")
        pointer_code = "0x73" + link.address[2:].lower() + "60005260206000f3"
        w3.provider.make_request("anvil_setCode", [LINK_POINTER, pointer_code])

        usdc = _deploy(w3, "MockERC20.sol", "MockERC20", "USD Coin", "USDC")
        btc_feed = _deploy(
            w3, "MockAggregatorV3.sol", "MockAggregatorV3", 8, 50_000 * 10**8
        )
        factory = _deploy(w3, "SyntheticAssetFactory.sol", "SyntheticAssetFactory")
        asset_id = b"sBTC".ljust(32, b"\x00")
        _send(
            w3,
            factory.functions.createSynthetic(
                asset_id,
                usdc.address,
                btc_feed.address,
                w3.eth.accounts[9],
                b"job".ljust(32, b"\x00"),
                10**15,
            ),
            deployer,
        )
        for holder in (alice, deployer):
            _send(w3, usdc.functions.mint(holder, 1_000_000 * E18), deployer)
            _send(w3, usdc.functions.approve(factory.address, 2**255), holder)
        mint_receipt = _send(
            w3, factory.functions.mintSynthetic(asset_id, 90_000 * E18, E18), alice
        )
        _send(
            w3, factory.functions.mintSynthetic(asset_id, 300_000 * E18, E18), deployer
        )

        weth = _deploy(w3, "MockERC20.sol", "MockERC20", "Wrapped Ether", "WETH")
        dai = _deploy(w3, "MockERC20.sol", "MockERC20", "Dai", "DAI")
        weth_feed = _deploy(
            w3, "MockAggregatorV3.sol", "MockAggregatorV3", 8, 2_000 * 10**8
        )
        dai_feed = _deploy(w3, "MockAggregatorV3.sol", "MockAggregatorV3", 8, 10**8)
        manager = _deploy(w3, "LiquidityPoolManager.sol", "FluxionLiquidityPoolManager")
        pool_receipt = _send(
            w3,
            manager.functions.createPool(
                [weth.address, dai.address],
                [5 * 10**17, 5 * 10**17],
                3 * 10**15,
                100,
                [weth_feed.address, dai_feed.address],
                [3600, 3600],
            ),
            deployer,
        )
        pool_id = manager.events.PoolCreated().process_receipt(pool_receipt)[0]["args"][
            "poolId"
        ]
        for token, amount in ((weth, 10 * E18), (dai, 20_000 * E18)):
            _send(w3, token.functions.mint(alice, amount), deployer)
            _send(w3, token.functions.approve(manager.address, amount), alice)
        _send(
            w3,
            manager.functions.addLiquidity(pool_id, [10 * E18, 20_000 * E18]),
            alice,
        )

        engine = _deploy(
            w3,
            "SyntheticLiquidationEngine.sol",
            "SyntheticLiquidationEngine",
            factory.address,
            usdc.address,
        )
        # The engine pays liquidator top-ups from this reserve.
        _send(w3, usdc.functions.mint(engine.address, 100_000 * E18), deployer)
        token = _deploy(
            w3,
            "FluxionGovernanceToken.sol",
            "FluxionGovernanceToken",
            "Fluxion Governance",
            "FLX",
            w3.eth.accounts[4],
        )
        _send(w3, token.functions.mint(alice, 1_000 * E18), deployer)

        yield SimpleNamespace(
            w3=w3,
            url=url,
            alice=alice,
            deployer=deployer,
            asset_id=asset_id,
            usdc=usdc,
            btc_feed=btc_feed,
            factory=factory,
            manager=manager,
            engine=engine,
            token=token,
            pool_id="0x" + bytes(pool_id).hex(),
            weth=weth,
            dai=dai,
            mint_tx="0x" + mint_receipt["transactionHash"].hex().removeprefix("0x"),
        )
    finally:
        node.terminate()
        node.wait(timeout=10)


def make_service(chain, **overrides) -> BlockchainService:
    values = dict(
        BLOCKCHAIN_ENABLED=True,
        ETH_RPC_URL=chain.url,
        ETH_CHAIN_ID=31337,
        SYNTHETIC_ASSET_ADDRESS=chain.factory.address,
        LIQUIDITY_POOL_ADDRESS=chain.manager.address,
        LIQUIDATION_ENGINE_ADDRESS=chain.engine.address,
        GOVERNANCE_TOKEN_ADDRESS=chain.token.address,
        BLOCKCHAIN_PRIVATE_KEY=OPERATOR_KEY,
    )
    values.update(overrides)
    return BlockchainService(BlockchainSettings(**values))


@pytest.fixture
async def service(chain):
    instance = make_service(chain)
    yield instance
    await instance.shutdown()


@pytest.fixture
def snapshot(chain):
    """Roll the chain back after a test that changes shared state."""
    snapshot_id = chain.w3.provider.make_request("evm_snapshot", [])["result"]
    yield
    chain.w3.provider.make_request("evm_revert", [snapshot_id])


# ------------------------------------------------------------------- status


async def test_status_reports_chain_signer_and_contracts(service, chain):
    report = await service.status()
    assert report["connected"] is True
    assert report["network"]["chain_id"] == 31337
    assert report["network"]["chain_id_matches"] is True
    assert report["signer"]["address"] == chain.deployer
    assert report["signer"]["can_send"] is True
    assert report["signer"]["balance"] is not None
    assert all(info["deployed"] for info in report["contracts"].values())
    assert "127.0.0.1" in report["network"]["rpc"]


async def test_status_detects_chain_id_mismatch(chain):
    service = make_service(chain, ETH_CHAIN_ID=1)
    try:
        report = await service.status()
        assert report["connected"] is True
        assert report["network"]["chain_id_matches"] is False
        assert report["signer"]["can_send"] is False
        with pytest.raises(BlockchainConfigError, match="chain id"):
            await service.refresh_price("sBTC")
    finally:
        await service.shutdown()


async def test_status_reports_undeployed_contract(chain):
    service = make_service(chain, GOVERNANCE_TOKEN_ADDRESS="0x" + "11" * 20)
    try:
        report = await service.status()
        assert report["contracts"]["FluxionGovernanceToken"]["deployed"] is False
        assert report["contracts"]["SyntheticAssetFactory"]["deployed"] is True
    finally:
        await service.shutdown()


# ---------------------------------------------------------------- synthetics


async def test_list_synthetics(service, chain):
    data = await service.list_synthetics()
    assert data["total"] == 2 - 1
    item = data["items"][0]
    assert item["symbol"] == "sBTC"
    assert item["asset_id"] == "0x" + chain.asset_id.hex()
    assert item["active"] is True
    assert item["oracle"]["price"] == "50000"
    assert item["oracle"]["stale"] is False
    assert item["collateral_token"]["symbol"] == "USDC"
    assert item["synthetic_token"]["total_supply"] == "2"
    assert item["total_minted"] == "2"
    assert data["parameters"]["min_collateral_ratio_bps"] > 0


async def test_get_synthetic_by_symbol_and_hex(service, chain):
    by_symbol = await service.get_synthetic("sBTC")
    by_hex = await service.get_synthetic("0x" + chain.asset_id.hex())
    assert by_symbol["asset_id"] == by_hex["asset_id"]
    assert by_symbol["parameters"]["liquidation_ratio_bps"] > 0


async def test_unknown_synthetic_is_not_found(service):
    with pytest.raises(BlockchainNotFoundError):
        await service.get_synthetic("sNOPE")
    with pytest.raises(BlockchainInputError):
        await service.get_synthetic("not a valid id!")


async def test_position_health(service, chain):
    position = await service.get_position("sBTC", chain.alice)
    assert position["collateral"] == "90000"
    assert position["debt"] == "1"
    assert position["is_liquidatable"] is False
    assert position["health"] == "healthy"
    direct = chain.factory.functions.getPosition(chain.asset_id, chain.alice).call()
    assert position["collateral_ratio_bps"] == direct[2]

    empty = await service.get_position("sBTC", chain.w3.eth.accounts[7])
    assert empty["health"] == "no_debt"
    assert empty["debt"] == "0"


async def test_stale_oracle_is_flagged(service, chain, snapshot):
    chain.w3.provider.make_request("evm_increaseTime", [10 * 24 * 3600])
    chain.w3.provider.make_request("evm_mine", [])
    asset = await service.get_synthetic("sBTC")
    assert asset["oracle"] is None or asset["oracle"]["stale"] is True


# --------------------------------------------------------------------- pools


async def test_pools_are_discovered_from_events(service, chain):
    data = await service.list_pools()
    assert data["total"] == 1
    pool = data["items"][0]
    assert pool["pool_id"] == chain.pool_id
    assert pool["active"] is True
    assert pool["fee"] == "0.003"
    assert pool["fee_percent"] == "0.3"
    assert [a["symbol"] for a in pool["assets"]] == ["WETH", "DAI"]
    assert pool["assets"][0]["weight_percent"] == "50"
    assert pool["assets"][0]["oracle_price_raw"] == str(2_000 * 10**8)
    assert pool["amplification"] == 100


async def test_pool_detail_and_user_liquidity(service, chain):
    pool = await service.get_pool(chain.pool_id)
    assert pool["total_liquidity_raw"] != "0"
    liquidity = await service.get_user_liquidity(chain.pool_id, chain.alice)
    assert liquidity["liquidity_raw"] != "0"
    pools = await service.get_user_pools(chain.alice)
    assert pools["total"] == 1 and pools["pool_ids"] == [chain.pool_id]
    nobody = await service.get_user_pools(chain.w3.eth.accounts[8])
    assert nobody["total"] == 0


async def test_unknown_pool_is_not_found(service):
    with pytest.raises(BlockchainNotFoundError):
        await service.get_pool("0x" + "ab" * 32)
    with pytest.raises(BlockchainInputError):
        await service.get_pool("0x1234")


# -------------------------------------------------------------- liquidations


async def test_liquidation_status_and_defaults(service, chain):
    status = await service.liquidation_status()
    assert status["paused"] is False
    assert status["vault"] == chain.factory.address
    assert status["insurance_fund"]["token"]["symbol"] == "USDC"
    assert status["insurance_fund"]["balance"] == "100000"
    assert (
        status["tiers"]["soft"]["ratio_bps"] > status["tiers"]["critical"]["ratio_bps"]
    )
    stats = await service.get_liquidator_stats(chain.deployer)
    assert stats["total_liquidations"] == 0
    auction = await service.get_auction("sBTC", chain.alice)
    assert auction["active"] is False


# ---------------------------------------------------------------- governance


async def test_governance_token_views(service, chain):
    info = await service.token_info()
    assert info["symbol"] == "FLX"
    assert info["treasury"] == chain.w3.eth.accounts[4]
    account = await service.token_account(chain.alice)
    assert account["balance"] == "1000"
    assert account["staking"]["staked"] == "0"
    assert account["blacklisted"] is False


# -------------------------------------------------------------------- events


async def test_events_and_transaction_decoding(service, chain):
    events = await service.get_events("factory", "Minted")
    assert len(events["items"]) == 2
    assert events["items"][0]["block_number"] >= events["items"][1]["block_number"]
    users = {item["args"]["user"] for item in events["items"]}
    assert chain.alice in users

    tx = await service.get_transaction(chain.mint_tx)
    assert tx["status"] == "success"
    assert any(
        e["event"] == "Minted" and e["contract"] == "SyntheticAssetFactory"
        for e in tx["events"]
    )

    with pytest.raises(BlockchainNotFoundError):
        await service.get_transaction("0x" + "cd" * 32)
    with pytest.raises(BlockchainInputError):
        await service.get_events("factory", "NoSuchEvent")
    with pytest.raises(BlockchainInputError):
        await service.get_events("nothing", "Minted")


# ------------------------------------------------------------ operator writes


async def test_operator_pause_and_resume_liquidations(service, chain, snapshot):
    result = await service.set_liquidations_paused(True)
    assert result["transaction"]["status"] == "success"
    assert (await service.liquidation_status())["paused"] is True
    await service.set_liquidations_paused(False)
    assert (await service.liquidation_status())["paused"] is False


async def test_operator_toggles_pool(service, chain, snapshot):
    await service.set_pool_active(chain.pool_id, False)
    assert (await service.get_pool(chain.pool_id))["active"] is False
    await service.set_pool_active(chain.pool_id, True)
    assert (await service.get_pool(chain.pool_id))["active"] is True


async def test_operator_refreshes_price(service, chain, snapshot):
    chain.btc_feed.functions.setAnswer(60_000 * 10**8).transact(
        {"from": chain.deployer}
    )
    result = await service.refresh_price("sBTC")
    assert result["transaction"]["status"] == "success"
    assert any(e["event"] == "PriceUpdated" for e in result["transaction"]["events"])
    asset = await service.get_synthetic("sBTC")
    assert asset["cached_price"] == "60000"


async def test_revert_reason_is_surfaced(service, chain, snapshot):
    with pytest.raises(BlockchainRevertError):
        await service.liquidate("sBTC", chain.alice, "0.5")


async def test_signer_is_required_for_writes(chain):
    service = make_service(chain, BLOCKCHAIN_PRIVATE_KEY=None)
    try:
        with pytest.raises(BlockchainConfigError, match="signer"):
            await service.refresh_price("sBTC")
    finally:
        await service.shutdown()


async def test_keeper_liquidates_an_unhealthy_position(service, chain, snapshot):
    # The factory multiplies collateral by the asset price when computing the
    # collateral ratio, so a very low price pushes the position under water.
    chain.btc_feed.functions.setAnswer(1_000).transact({"from": chain.deployer})
    await service.refresh_price("sBTC")
    position = await service.get_position("sBTC", chain.alice)
    assert position["is_liquidatable"] is True
    assert position["health"] == "liquidatable"

    result = await service.liquidate("sBTC", chain.alice, "0.5")
    assert result["transaction"]["status"] == "success"
    assert "approval" in result
    assert any(e["event"] == "Liquidated" for e in result["transaction"]["events"])

    after = await service.get_position("sBTC", chain.alice)
    assert after["debt"] == "0.5"
    stats = await service.get_liquidator_stats(chain.deployer)
    assert stats["total_liquidations"] == 1


# ------------------------------------------------------ unsigned transactions


async def test_prepare_mint_includes_approval_when_needed(service, chain):
    bob = chain.w3.eth.accounts[3]
    chain.usdc.functions.mint(bob, 500 * E18).transact({"from": chain.deployer})
    prepared = await service.prepare_transaction(
        "mint",
        bob,
        {"asset_id": "sBTC", "collateral_amount": "300", "mint_amount": "0.002"},
    )
    assert prepared["simulated"] is False
    assert len(prepared["approvals"]) == 1
    approval = prepared["approvals"][0]
    assert approval["token"] == chain.usdc.address
    assert approval["spender"] == chain.factory.address
    assert approval["transaction"]["to"] == chain.usdc.address
    assert prepared["transaction"]["to"] == chain.factory.address
    assert prepared["transaction"]["chainId"] == 31337
    assert prepared["transaction"]["from"] == bob


async def test_prepare_mint_is_simulated_once_approved(service, chain):
    bob = chain.w3.eth.accounts[4]
    chain.usdc.functions.mint(bob, 500 * E18).transact({"from": chain.deployer})
    chain.usdc.functions.approve(chain.factory.address, 500 * E18).transact(
        {"from": bob}
    )
    prepared = await service.prepare_transaction(
        "mint",
        bob,
        {"asset_id": "sBTC", "collateral_amount": "300", "mint_amount": "0.002"},
    )
    assert prepared["simulated"] is True
    assert prepared["approvals"] == []
    assert prepared["transaction"]["gas"] > 21_000

    with pytest.raises(BlockchainRevertError):
        await service.prepare_transaction(
            "burn", bob, {"asset_id": "sBTC", "amount": "5"}
        )


async def test_prepared_transaction_is_signable_and_valid(service, chain):
    """Sign a prepared transaction like a wallet would, and mine it."""
    from eth_account import Account

    wallet = Account.create()
    chain.w3.eth.send_transaction(
        {"from": chain.deployer, "to": wallet.address, "value": 10**18}
    )
    chain.usdc.functions.mint(wallet.address, 400 * E18).transact(
        {"from": chain.deployer}
    )
    approve = chain.usdc.functions.approve(
        chain.factory.address, 400 * E18
    ).build_transaction({"from": wallet.address, "nonce": 0})
    chain.w3.eth.wait_for_transaction_receipt(
        chain.w3.eth.send_raw_transaction(
            wallet.sign_transaction(approve).raw_transaction
        )
    )
    prepared = await service.prepare_transaction(
        "mint",
        wallet.address,
        {"asset_id": "sBTC", "collateral_amount": "300", "mint_amount": "0.001"},
    )
    tx = {key: value for key, value in prepared["transaction"].items() if key != "from"}
    receipt = chain.w3.eth.wait_for_transaction_receipt(
        chain.w3.eth.send_raw_transaction(wallet.sign_transaction(tx).raw_transaction)
    )
    assert receipt["status"] == 1
    position = await service.get_position("sBTC", wallet.address)
    assert position["debt"] == "0.001"


async def test_prepare_add_liquidity_remove_and_stake(service, chain):
    carol = chain.w3.eth.accounts[6]
    prepared = await service.prepare_transaction(
        "add_liquidity",
        carol,
        {"pool_id": chain.pool_id, "amounts": ["1", "0"]},
    )
    assert prepared["function"] == "addLiquidity"
    assert [a["token"] for a in prepared["approvals"]] == [chain.weth.address]

    removal = await service.prepare_transaction(
        "remove_liquidity", chain.alice, {"pool_id": chain.pool_id, "percentage": 10}
    )
    assert removal["simulated"] is True and removal["approvals"] == []

    stake = await service.prepare_transaction(
        "stake", chain.alice, {"amount": "10", "lock_period": 0}
    )
    assert stake["function"] == "stake"

    with pytest.raises(BlockchainInputError):
        await service.prepare_transaction(
            "remove_liquidity", chain.alice, {"pool_id": chain.pool_id, "percentage": 0}
        )
    with pytest.raises(BlockchainInputError):
        await service.prepare_transaction("teleport", chain.alice, {})
    with pytest.raises(BlockchainInputError):
        await service.prepare_transaction(
            "add_liquidity", carol, {"pool_id": chain.pool_id, "amounts": ["1"]}
        )


async def test_event_range_is_limited(chain, snapshot):
    chain.w3.provider.make_request("anvil_mine", [100])
    small = make_service(chain, BLOCKCHAIN_LOG_CHUNK_SIZE=1)
    try:
        with pytest.raises(BlockchainInputError, match="range too large"):
            await small.get_events("factory", "Minted", from_block=0)
    finally:
        await small.shutdown()


# ------------------------------------------------------- through the HTTP API


def bearer(roles):
    token = JWTService().create_access_token(
        {"user_id": str(uuid4()), "email": "chain@example.com", "roles": roles}
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def http(chain, monkeypatch):
    instance = make_service(chain)
    monkeypatch.setattr(chain_routes, "get_blockchain_service", lambda: instance)
    monkeypatch.setattr(market_routes, "get_blockchain_service", lambda: instance)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    await instance.shutdown()


async def test_http_reads_return_live_chain_data(http, chain):
    status = (await http.get("/api/v1/blockchain/status")).json()["data"]
    assert status["connected"] is True and status["network"]["chain_id"] == 31337

    listing = (await http.get("/api/v1/blockchain/synthetics")).json()["data"]
    assert listing["items"][0]["symbol"] == "sBTC"

    position = await http.get(
        f"/api/v1/blockchain/synthetics/sBTC/positions/{chain.alice}"
    )
    assert position.json()["data"]["health"] == "healthy"

    pools = (await http.get("/api/v1/blockchain/pools")).json()["data"]
    assert pools["items"][0]["pool_id"] == chain.pool_id

    missing = await http.get("/api/v1/blockchain/synthetics/sNOPE")
    assert missing.status_code == 404 and missing.json()["success"] is False


async def test_http_markets_serve_onchain_data(http, chain):
    synthetics = (await http.get("/api/v1/markets/synthetics?source=onchain")).json()
    assert synthetics["source"] == "onchain" and synthetics["total"] == 1
    assert synthetics["data"][0]["symbol"] == "sBTC"
    assert synthetics["data"][0]["price"] == 50000.0
    pools = (await http.get("/api/v1/markets/pools?source=onchain")).json()
    assert pools["data"][0]["pair"] == "WETH/DAI"
    assert pools["data"][0]["fee_percent"] == 0.3
    default = (await http.get("/api/v1/markets/synthetics")).json()
    assert "source" not in default


async def test_http_operator_write_is_role_gated(http, chain, snapshot):
    url = "/api/v1/blockchain/synthetics/sBTC/refresh-price"
    assert (await http.post(url, headers=bearer(["user"]))).status_code == 403
    assert (await http.post(url)).status_code in (401, 403)
    done = await http.post(url, headers=bearer(["risk_manager"]))
    assert done.status_code == 200
    assert done.json()["data"]["transaction"]["status"] == "success"


async def test_http_prepare_and_revert_mapping(http, chain):
    bob = chain.w3.eth.accounts[3]
    ok = await http.post(
        "/api/v1/blockchain/transactions/prepare",
        headers=bearer(["user"]),
        json={"action": "claim_rewards", "sender": bob},
    )
    assert ok.status_code == 200
    transaction = ok.json()["data"]["transaction"]
    assert transaction["to"] == chain.token.address and transaction["chainId"] == 31337

    reverted = await http.post(
        "/api/v1/blockchain/transactions/prepare",
        headers=bearer(["user"]),
        json={"action": "burn", "sender": bob, "asset_id": "sBTC", "amount": "5"},
    )
    assert reverted.status_code == 409
    invalid = await http.post(
        "/api/v1/blockchain/transactions/prepare",
        headers=bearer(["user"]),
        json={"action": "mint", "sender": bob, "asset_id": "sBTC"},
    )
    assert invalid.status_code == 422
