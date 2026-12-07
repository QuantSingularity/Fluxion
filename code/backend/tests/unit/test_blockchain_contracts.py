import importlib.util
import json
from pathlib import Path

import pytest
from config.settings import BlockchainSettings
from services.blockchain.contracts import (
    CONTRACT_SPECS,
    ERC20,
    GOVERNANCE_TOKEN,
    LIQUIDATION_ENGINE,
    POOL_MANAGER,
    SYNTHETIC_ASSET_FACTORY,
    load_abi,
    load_deployments,
    resolve_addresses,
)
from services.blockchain.errors import BlockchainConfigError

A1 = "0x" + "11" * 20
A2 = "0x" + "22" * 20
A3 = "0x" + "33" * 20
A4 = "0x" + "44" * 20


def functions(name):
    return {i["name"] for i in load_abi(name) if i["type"] == "function"}


def events(name):
    return {i["name"] for i in load_abi(name) if i["type"] == "event"}


class TestBundledAbis:
    def test_every_contract_has_an_abi(self):
        for name in (*CONTRACT_SPECS, ERC20):
            assert load_abi(name), name

    def test_factory_exposes_what_the_service_calls(self):
        assert {
            "getAssetCount",
            "assetIds",
            "syntheticAssets",
            "totalMinted",
            "getOraclePrice",
            "getPosition",
            "positions",
            "collateralOf",
            "syntheticOf",
            "mintSynthetic",
            "burnSynthetic",
            "refreshPrice",
            "MIN_CR",
            "LIQ_CR",
            "LIQ_BONUS",
            "STABILITY_FEE",
            "ORACLE_STALENESS",
            "MAX_LIQUIDATION_BPS",
        } <= functions(SYNTHETIC_ASSET_FACTORY)
        assert {"Minted", "PriceUpdated", "Liquidated"} <= events(
            SYNTHETIC_ASSET_FACTORY
        )

    def test_pool_manager_exposes_what_the_service_calls(self):
        assert {
            "getPool",
            "getAssetPrice",
            "getUserLiquidity",
            "getUserPoolCount",
            "getUserPoolAtIndex",
            "addLiquidity",
            "removeLiquidity",
            "activatePool",
            "deactivatePool",
        } <= functions(POOL_MANAGER)
        assert "PoolCreated" in events(POOL_MANAGER)

    def test_engine_exposes_what_the_service_calls(self):
        assert {
            "liquidate",
            "startAuction",
            "pauseLiquidations",
            "resumeLiquidations",
            "liquidationsPaused",
            "liquidatorStats",
            "auctions",
            "getAuctionBonus",
            "totalBadDebt",
            "totalLiquidatedUSD",
            "insuranceFund",
            "vault",
        } <= functions(LIQUIDATION_ENGINE)

    def test_token_exposes_what_the_service_calls(self):
        assert {
            "stake",
            "unstake",
            "claimRewards",
            "stakingInfo",
            "pendingRewards",
            "getVotes",
            "blacklisted",
            "whitelisted",
            "getVestingScheduleCount",
            "totalStaked",
            "rewardRate",
        } <= functions(GOVERNANCE_TOKEN)

    def test_unknown_abi_is_a_config_error(self):
        with pytest.raises(BlockchainConfigError):
            load_abi("DoesNotExist")


class TestSettingsAddressFields:
    def test_settings_names_match_contract_specs(self):
        fields = BlockchainSettings.model_fields
        for spec in CONTRACT_SPECS.values():
            assert spec.setting in fields

    def test_blockchain_is_disabled_by_default(self):
        assert BlockchainSettings().BLOCKCHAIN_ENABLED is False

    def test_empty_address_means_unset(self, monkeypatch):
        monkeypatch.setenv("SYNTHETIC_ASSET_ADDRESS", "  ")
        assert BlockchainSettings().SYNTHETIC_ASSET_ADDRESS is None

    @pytest.mark.parametrize("bad", ["0x12", "not-an-address", "0x" + "zz" * 20])
    def test_malformed_address_is_rejected(self, monkeypatch, bad):
        monkeypatch.setenv("LIQUIDATION_ENGINE_ADDRESS", bad)
        with pytest.raises(ValueError):
            BlockchainSettings()

    def test_private_key_is_normalised_and_hidden(self, monkeypatch):
        monkeypatch.setenv("BLOCKCHAIN_PRIVATE_KEY", "AB" * 32)
        settings = BlockchainSettings()
        assert settings.BLOCKCHAIN_PRIVATE_KEY == "0x" + "ab" * 32
        assert "abab" not in repr(settings)

    @pytest.mark.parametrize("bad", ["short", "0x" + "g" * 64, "ab" * 33])
    def test_malformed_private_key_is_rejected(self, monkeypatch, bad):
        monkeypatch.setenv("BLOCKCHAIN_PRIVATE_KEY", bad)
        with pytest.raises(ValueError):
            BlockchainSettings()

    def test_rpc_url_must_be_http(self, monkeypatch):
        monkeypatch.setenv("ETH_RPC_URL", "ws://localhost:8546")
        with pytest.raises(ValueError):
            BlockchainSettings()

    @pytest.mark.parametrize(
        "name, value",
        [
            ("BLOCKCHAIN_GAS_LIMIT_MULTIPLIER", "0.5"),
            ("BLOCKCHAIN_CONFIRMATIONS", "0"),
            ("BLOCKCHAIN_REQUEST_TIMEOUT", "0"),
        ],
    )
    def test_numeric_bounds(self, monkeypatch, name, value):
        monkeypatch.setenv(name, value)
        with pytest.raises(ValueError):
            BlockchainSettings()


class TestAddressResolution:
    def settings(self, **values):
        return BlockchainSettings(**values)

    def test_settings_resolve_to_checksummed_addresses(self):
        resolved = resolve_addresses(
            self.settings(
                SYNTHETIC_ASSET_ADDRESS=A1,
                LIQUIDITY_POOL_ADDRESS=A2,
                LIQUIDATION_ENGINE_ADDRESS=A3,
                GOVERNANCE_TOKEN_ADDRESS=A4,
            )
        )
        assert resolved[SYNTHETIC_ASSET_FACTORY].lower() == A1
        assert resolved[POOL_MANAGER].lower() == A2
        assert resolved[LIQUIDATION_ENGINE].lower() == A3
        assert resolved[GOVERNANCE_TOKEN].lower() == A4

    def test_unset_contracts_resolve_to_none(self):
        resolved = resolve_addresses(self.settings(SYNTHETIC_ASSET_ADDRESS=A1))
        assert resolved[POOL_MANAGER] is None

    def test_deployments_file_nested_and_flat(self, tmp_path):
        nested = tmp_path / "nested.json"
        nested.write_text(
            json.dumps({"chainId": 1, "contracts": {SYNTHETIC_ASSET_FACTORY: A1}})
        )
        flat = tmp_path / "flat.json"
        flat.write_text(json.dumps({POOL_MANAGER: A2, "Unrelated": A3}))
        assert load_deployments(str(nested)) == {
            SYNTHETIC_ASSET_FACTORY: load_deployments(str(nested))[
                SYNTHETIC_ASSET_FACTORY
            ]
        }
        assert list(load_deployments(str(flat))) == [POOL_MANAGER]

    def test_settings_override_the_deployments_file(self, tmp_path):
        path = tmp_path / "deployments.json"
        path.write_text(json.dumps({SYNTHETIC_ASSET_FACTORY: A1, POOL_MANAGER: A2}))
        resolved = resolve_addresses(
            self.settings(
                SYNTHETIC_ASSET_ADDRESS=A3, BLOCKCHAIN_DEPLOYMENTS_FILE=str(path)
            )
        )
        assert resolved[SYNTHETIC_ASSET_FACTORY].lower() == A3
        assert resolved[POOL_MANAGER].lower() == A2

    def test_bad_deployments_files_are_config_errors(self, tmp_path):
        with pytest.raises(BlockchainConfigError):
            load_deployments(str(tmp_path / "missing.json"))
        broken = tmp_path / "broken.json"
        broken.write_text("{not json")
        with pytest.raises(BlockchainConfigError):
            load_deployments(str(broken))
        invalid = tmp_path / "invalid.json"
        invalid.write_text(json.dumps({SYNTHETIC_ASSET_FACTORY: "0x12"}))
        with pytest.raises(Exception, match="deployments file entry"):
            load_deployments(str(invalid))


def load_sync_script():
    path = Path(__file__).resolve().parents[2] / "scripts" / "sync_blockchain_abis.py"
    spec = importlib.util.spec_from_file_location("sync_blockchain_abis", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestAbiSyncScript:
    def build_output(self, root: Path) -> None:
        for source, contract in load_sync_script().CONTRACTS.values():
            folder = root / source
            folder.mkdir(parents=True, exist_ok=True)
            abi = [{"type": "function", "name": "marker", "inputs": [], "outputs": []}]
            (folder / f"{contract}.json").write_text(json.dumps({"abi": abi}))

    def test_copies_each_contract_abi_to_any_target(self, tmp_path):
        script = load_sync_script()
        out, target = tmp_path / "out", tmp_path / "elsewhere" / "abi"
        self.build_output(out)
        assert script.sync(out, target) == len(script.CONTRACTS)
        written = sorted(path.name for path in target.glob("*.json"))
        assert written == sorted(f"{name}.json" for name in script.CONTRACTS)
        assert json.loads((target / written[0]).read_text())[0]["name"] == "marker"

    def test_missing_build_output_is_reported(self, tmp_path):
        assert load_sync_script().sync(tmp_path / "no-build", tmp_path / "abi") == -1

    def test_script_covers_every_protocol_contract(self):
        assert set(load_sync_script().CONTRACTS) == set(CONTRACT_SPECS)
