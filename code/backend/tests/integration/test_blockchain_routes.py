from uuid import uuid4

import pytest
from api.routes import blockchain as blockchain_routes
from api.routes import markets as markets_routes
from app.main import app
from fastapi.testclient import TestClient
from services.auth.jwt_service import JWTService
from services.blockchain import (
    BlockchainNotFoundError,
    BlockchainRevertError,
    BlockchainUnavailableError,
    reset_blockchain_service,
)

BASE = "/api/v1/blockchain"
ADDRESS = "0x" + "c1" * 20
ASSET_HEX = "0x" + "73425443" + "00" * 28
POOL_HEX = "0x" + "01" * 32
TX_HEX = "0x" + "aa" * 32


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
async def fresh_singleton():
    await reset_blockchain_service()
    yield
    await reset_blockchain_service()


def headers(roles=None):
    token = JWTService().create_access_token(
        {
            "user_id": str(uuid4()),
            "email": "chain@example.com",
            "roles": roles or ["user"],
        }
    )
    return {"Authorization": f"Bearer {token}"}


class StubService:
    """Records calls and returns canned data, or raises a configured error."""

    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def _record(self, name, *args):
        self.calls.append((name, *args))
        if self.error is not None:
            raise self.error

    async def status(self):
        return {"enabled": True, "connected": True}

    def contracts_info(self):
        self._record("contracts_info")
        return {"SyntheticAssetFactory": {"address": ADDRESS}}

    async def list_synthetics(self, limit=50, offset=0):
        self._record("list_synthetics", limit, offset)
        return {
            "total": 2,
            "limit": limit,
            "offset": offset,
            "parameters": {"min_collateral_ratio_bps": 15000},
            "items": [synthetic("sBTC", "50000"), synthetic("sETH", "3000")],
        }

    async def get_synthetic(self, asset_id):
        self._record("get_synthetic", asset_id)
        item = synthetic(asset_id, "50000")
        item["parameters"] = {"min_collateral_ratio_bps": 15000}
        return item

    async def list_pools(self, limit=50, offset=0, from_block=None):
        self._record("list_pools", limit, offset, from_block)
        return {"total": 1, "limit": limit, "offset": offset, "items": [pool()]}

    async def get_pool(self, pool_id):
        self._record("get_pool", pool_id)
        return pool()

    async def get_position(self, asset_id, address):
        self._record("get_position", asset_id, address)
        return {"health": "healthy"}

    async def get_events(self, contract, event, from_block, to_block, limit):
        self._record("get_events", contract, event, from_block, to_block, limit)
        return {"items": []}

    async def get_transaction(self, tx_hash):
        self._record("get_transaction", tx_hash)
        return {"status": "success"}

    async def prepare_transaction(self, action, sender, params):
        self._record("prepare_transaction", action, sender, params)
        return {"action": action, "transaction": {"to": ADDRESS}}

    async def refresh_price(self, asset_id):
        self._record("refresh_price", asset_id)
        return {"transaction": {"status": "success"}}

    async def liquidate(self, asset_id, user, debt_repaid):
        self._record("liquidate", asset_id, user, debt_repaid)
        return {"transaction": {"status": "success"}}

    async def start_auction(self, asset_id, user):
        self._record("start_auction", asset_id, user)
        return {"transaction": {"status": "success"}}

    async def set_liquidations_paused(self, paused):
        self._record("set_liquidations_paused", paused)
        return {"transaction": {"status": "success"}}

    async def set_pool_active(self, pool_id, active):
        self._record("set_pool_active", pool_id, active)
        return {"transaction": {"status": "success"}}


def synthetic(symbol, price):
    return {
        "asset_id": "0x" + symbol.encode().hex().ljust(64, "0"),
        "symbol": symbol,
        "active": True,
        "synthetic_token": {"name": f"Synthetic {symbol}", "address": ADDRESS},
        "collateral_token": {"symbol": "USDC"},
        "oracle": {"price": price, "stale": False},
        "cached_price": price,
        "total_minted": "3",
    }


def pool():
    return {
        "pool_id": POOL_HEX,
        "active": True,
        "fee_percent": "0.3",
        "amplification": 100,
        "total_liquidity": "30000",
        "assets": [
            {"symbol": "WETH", "address": ADDRESS, "weight_percent": "50"},
            {"symbol": "DAI", "address": ADDRESS, "weight_percent": "50"},
        ],
    }


@pytest.fixture
def stub(monkeypatch):
    service = StubService()
    monkeypatch.setattr(blockchain_routes, "get_blockchain_service", lambda: service)
    monkeypatch.setattr(markets_routes, "get_blockchain_service", lambda: service)
    return service


class TestDisabledByDefault:
    def test_status_is_reachable_and_reports_disabled(self, client):
        res = client.get(f"{BASE}/status")
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["enabled"] is False and data["connected"] is False

    @pytest.mark.parametrize(
        "path",
        [
            "/contracts",
            "/synthetics",
            "/synthetics/sBTC",
            f"/synthetics/sBTC/positions/{ADDRESS}",
            "/pools",
            f"/pools/{POOL_HEX}",
            "/liquidation/status",
            "/governance-token",
            f"/transactions/{TX_HEX}",
        ],
    )
    def test_reads_are_unavailable_when_disabled(self, client, path):
        res = client.get(BASE + path)
        assert res.status_code == 503
        assert "disabled" in res.json()["error"]

    def test_markets_default_is_the_simulated_snapshot(self, client):
        res = client.get("/api/v1/markets/synthetics")
        assert res.status_code == 200
        body = res.json()
        assert body["success"] is True and body["total"] > 0
        assert "source" not in body

    def test_markets_onchain_is_unavailable_when_disabled(self, client):
        assert (
            client.get("/api/v1/markets/synthetics?source=onchain").status_code == 503
        )
        assert client.get("/api/v1/markets/pools?source=onchain").status_code == 503

    def test_markets_rejects_unknown_sources(self, client):
        assert client.get("/api/v1/markets/pools?source=moon").status_code == 422


class TestAuthorization:
    def test_prepare_requires_authentication(self, client):
        body = {"action": "claim_rewards", "sender": ADDRESS}
        assert client.post(f"{BASE}/transactions/prepare", json=body).status_code in (
            401,
            403,
        )

    @pytest.mark.parametrize(
        "method, path, body",
        [
            ("post", f"/synthetics/sBTC/refresh-price", None),
            (
                "post",
                "/liquidation/liquidate",
                {"asset_id": "sBTC", "user": ADDRESS, "debt_repaid": "1"},
            ),
            ("post", "/liquidation/auctions", {"asset_id": "sBTC", "user": ADDRESS}),
            ("post", "/liquidation/pause", None),
            ("post", "/liquidation/resume", None),
            ("post", f"/pools/{POOL_HEX}/activate", None),
            ("post", f"/pools/{POOL_HEX}/deactivate", None),
        ],
    )
    def test_operator_routes_reject_anonymous_and_plain_users(
        self, client, stub, method, path, body
    ):
        anonymous = getattr(client, method)(BASE + path, json=body)
        assert anonymous.status_code in (401, 403)
        plain = getattr(client, method)(
            BASE + path, json=body, headers=headers(["user"])
        )
        assert plain.status_code == 403
        assert stub.calls == []

    @pytest.mark.parametrize("role", ["admin", "super_admin", "risk_manager"])
    def test_operator_roles_are_accepted(self, client, stub, role):
        res = client.post(
            f"{BASE}/synthetics/sBTC/refresh-price", headers=headers([role])
        )
        assert res.status_code == 200
        assert stub.calls == [("refresh_price", "sBTC")]


class TestRoutesWithAStubService:
    def test_reads_use_the_success_envelope(self, client, stub):
        res = client.get(f"{BASE}/synthetics?limit=5&offset=2")
        assert res.status_code == 200
        assert res.json()["success"] is True
        assert stub.calls == [("list_synthetics", 5, 2)]

    def test_query_bounds_are_enforced(self, client, stub):
        for query in ("limit=0", "limit=201", "offset=-1"):
            assert client.get(f"{BASE}/synthetics?{query}").status_code == 422
        assert client.get(f"{BASE}/pools?from_block=-1").status_code == 422
        assert stub.calls == []

    def test_path_lengths_are_validated(self, client, stub):
        assert client.get(f"{BASE}/pools/0x1234").status_code == 422
        assert client.get(f"{BASE}/transactions/0x1234").status_code == 422
        assert client.get(f"{BASE}/synthetics/x/positions/0x12").status_code == 422
        assert stub.calls == []

    @pytest.mark.parametrize(
        "error, status",
        [
            (BlockchainNotFoundError("no such pool"), 404),
            (BlockchainRevertError("execution reverted: Pool inactive"), 409),
            (BlockchainUnavailableError("RPC endpoint unavailable"), 503),
        ],
    )
    def test_integration_errors_map_to_http_statuses(self, client, stub, error, status):
        stub.error = error
        res = client.get(f"{BASE}/pools/{POOL_HEX}")
        assert res.status_code == status
        assert res.json()["error"] == error.message

    def test_events_query_is_passed_through(self, client, stub):
        res = client.get(
            f"{BASE}/events?contract=factory&event=Minted&from_block=5&to_block=9&limit=7"
        )
        assert res.status_code == 200
        assert stub.calls == [("get_events", "factory", "Minted", 5, 9, 7)]
        assert client.get(f"{BASE}/events?contract=factory").status_code == 422
        assert (
            client.get(f"{BASE}/events?contract=a&event=b&limit=501").status_code == 422
        )

    def test_prepare_passes_only_supplied_parameters(self, client, stub):
        res = client.post(
            f"{BASE}/transactions/prepare",
            headers=headers(),
            json={
                "action": "mint",
                "sender": ADDRESS,
                "asset_id": "sBTC",
                "collateral_amount": "300.5",
                "mint_amount": 2,
            },
        )
        assert res.status_code == 200
        assert stub.calls == [
            (
                "prepare_transaction",
                "mint",
                ADDRESS,
                {"asset_id": "sBTC", "collateral_amount": "300.5", "mint_amount": 2},
            )
        ]

    @pytest.mark.parametrize(
        "body",
        [
            {"action": "teleport", "sender": ADDRESS},
            {"action": "mint", "sender": "0x12"},
            {"action": "remove_liquidity", "sender": ADDRESS, "percentage": 101},
            {"action": "stake", "sender": ADDRESS, "lock_period": -1},
            {"action": "add_liquidity", "sender": ADDRESS, "amounts": ["1"] * 17},
        ],
    )
    def test_prepare_validates_the_request_body(self, client, stub, body):
        res = client.post(f"{BASE}/transactions/prepare", headers=headers(), json=body)
        assert res.status_code == 422
        assert stub.calls == []

    def test_operator_liquidation_converts_the_amount_to_text(self, client, stub):
        res = client.post(
            f"{BASE}/liquidation/liquidate",
            headers=headers(["admin"]),
            json={"asset_id": "sBTC", "user": ADDRESS, "debt_repaid": 0.5},
        )
        assert res.status_code == 200
        assert stub.calls == [("liquidate", "sBTC", ADDRESS, "0.5")]

    def test_pause_resume_and_pool_toggle(self, client, stub):
        admin = headers(["admin"])
        client.post(f"{BASE}/liquidation/pause", headers=admin)
        client.post(f"{BASE}/liquidation/resume", headers=admin)
        client.post(f"{BASE}/pools/{POOL_HEX}/activate", headers=admin)
        client.post(f"{BASE}/pools/{POOL_HEX}/deactivate", headers=admin)
        assert stub.calls == [
            ("set_liquidations_paused", True),
            ("set_liquidations_paused", False),
            ("set_pool_active", POOL_HEX, True),
            ("set_pool_active", POOL_HEX, False),
        ]


class TestMarketsOnchainView:
    def test_synthetics_are_reshaped_for_the_existing_envelope(self, client, stub):
        res = client.get("/api/v1/markets/synthetics?source=onchain")
        body = res.json()
        assert res.status_code == 200
        assert body["source"] == "onchain" and body["total"] == 2
        first = body["data"][0]
        assert first["symbol"] == "sBTC" and first["price"] == 50000.0
        assert first["min_collateral_ratio"] == 150.0
        assert first["collateral_symbol"] == "USDC"
        assert first["source"] == "onchain"

    def test_search_and_pagination_apply_to_onchain_results(self, client, stub):
        res = client.get("/api/v1/markets/synthetics?source=onchain&search=seth")
        body = res.json()
        assert body["total"] == 1 and body["data"][0]["symbol"] == "sETH"
        assert stub.calls == [("list_synthetics", 200, 0)]
        paged = client.get("/api/v1/markets/assets?source=onchain&limit=1&offset=1")
        assert paged.json()["total"] == 2

    def test_pool_view(self, client, stub):
        res = client.get("/api/v1/markets/pools?source=onchain")
        item = res.json()["data"][0]
        assert item["pair"] == "WETH/DAI" and item["weights"] == [50.0, 50.0]
        assert item["fee_percent"] == 0.3 and item["total_liquidity"] == 30000.0
        detail = client.get(f"/api/v1/markets/pools/{POOL_HEX}?source=onchain")
        assert detail.json()["data"]["id"] == POOL_HEX

    def test_detail_routes_and_errors(self, client, stub):
        res = client.get("/api/v1/markets/synthetics/sBTC?source=onchain")
        assert res.json()["data"]["symbol"] == "sBTC"
        stub.error = BlockchainNotFoundError("synthetic asset is not registered")
        missing = client.get("/api/v1/markets/assets/sNOPE?source=onchain")
        assert missing.status_code == 404


def test_detailed_health_reports_the_blockchain_dependency(client):
    res = client.get("/api/v1/health/detailed")
    assert res.status_code == 200
    assert res.json()["dependencies"]["blockchain"] == {"status": "disabled"}
