import asyncio

import pytest
from aiohttp import ClientConnectionError
from config.settings import BlockchainSettings
from services.blockchain.client import ChainClient, map_exception, to_hex
from services.blockchain.errors import (
    BlockchainConfigError,
    BlockchainError,
    BlockchainRevertError,
    BlockchainTransactionError,
    BlockchainUnavailableError,
)
from web3.exceptions import (
    BadFunctionCallOutput,
    ContractLogicError,
    TimeExhausted,
    Web3RPCError,
)

KEY = "0x" + "ab" * 32


class TestExceptionMapping:
    def test_reverts(self):
        error = map_exception(ContractLogicError("execution reverted: Pool inactive"))
        assert isinstance(error, BlockchainRevertError)
        assert "Pool inactive" in error.message
        assert error.status_code == 409

    def test_missing_contract_code(self):
        error = map_exception(BadFunctionCallOutput("empty"))
        assert isinstance(error, BlockchainConfigError)

    def test_receipt_timeout(self):
        assert isinstance(
            map_exception(TimeExhausted("slow")), BlockchainTransactionError
        )

    def test_rpc_errors_split_into_reverts_and_failures(self):
        assert isinstance(
            map_exception(Web3RPCError("execution reverted: nope")),
            BlockchainRevertError,
        )
        failure = map_exception(Web3RPCError("nonce too low"))
        assert isinstance(failure, BlockchainTransactionError)

    def test_network_errors_do_not_leak_the_rpc_url(self):
        secret = "https://rpc.example/v3/SECRET-API-KEY"
        for exc in (
            ClientConnectionError(secret),
            ConnectionRefusedError(secret),
            asyncio.TimeoutError(secret),
        ):
            error = map_exception(exc)
            assert isinstance(error, BlockchainUnavailableError)
            assert "SECRET" not in error.message
            assert error.status_code == 503

    def test_unknown_errors_become_generic_blockchain_errors(self):
        error = map_exception(RuntimeError("boom"))
        assert type(error) is BlockchainError
        assert "boom" not in error.message

    def test_integration_errors_pass_through(self):
        original = BlockchainRevertError("x")
        assert map_exception(original) is original


def test_to_hex_variants():
    assert to_hex(b"\x01\x02") == "0x0102"
    assert to_hex("abcd") == "0xabcd"
    assert to_hex("0xabcd") == "0xabcd"


def make_client(**overrides) -> ChainClient:
    return ChainClient(BlockchainSettings(**overrides))


def test_signer_address_derives_from_the_key():
    assert make_client().signer_address is None
    client = make_client(BLOCKCHAIN_PRIVATE_KEY=KEY)
    assert client.signer_address.startswith("0x") and len(client.signer_address) == 42


class TestFeeSelection:
    @staticmethod
    def stub(client, base_fee, tip=2 * 10**9, gas_price=3 * 10**9):
        async def latest_block():
            return {"baseFeePerGas": base_fee} if base_fee is not None else {}

        async def rpc(method, awaitable):
            if hasattr(awaitable, "close"):
                awaitable.close()
            return {"eth_maxPriorityFeePerGas": tip, "eth_gasPrice": gas_price}[method]

        client.latest_block = latest_block
        client.rpc = rpc

    async def test_eip1559_fees(self):
        client = make_client()
        self.stub(client, base_fee=10 * 10**9)
        fees = await client._fee_fields()
        assert fees == {
            "maxFeePerGas": 2 * 10 * 10**9 + 2 * 10**9,
            "maxPriorityFeePerGas": 2 * 10**9,
        }

    async def test_legacy_fees_when_there_is_no_base_fee(self):
        client = make_client()
        self.stub(client, base_fee=None)
        assert await client._fee_fields() == {"gasPrice": 3 * 10**9}

    async def test_strategy_scales_the_priority_fee(self):
        client = make_client(GAS_PRICE_STRATEGY="high")
        self.stub(client, base_fee=10**9, tip=10**9)
        fees = await client._fee_fields()
        assert fees["maxPriorityFeePerGas"] == int(10**9 * 1.25)

    async def test_fee_above_the_cap_is_refused(self):
        client = make_client(MAX_GAS_PRICE=100)
        self.stub(client, base_fee=200 * 10**9)
        with pytest.raises(BlockchainTransactionError, match="MAX_GAS_PRICE"):
            await client._fee_fields()

    async def test_legacy_gas_price_above_the_cap_is_refused(self):
        client = make_client(MAX_GAS_PRICE=1)
        self.stub(client, base_fee=None, gas_price=5 * 10**9)
        with pytest.raises(BlockchainTransactionError, match="MAX_GAS_PRICE"):
            await client._fee_fields()


class TestSigningGuards:
    async def test_sending_needs_a_signer(self):
        with pytest.raises(BlockchainConfigError, match="signer"):
            await make_client().send("0x" + "11" * 20, "0x", "C", "f")

    async def test_wrong_chain_is_refused_before_signing(self):
        client = make_client(BLOCKCHAIN_PRIVATE_KEY=KEY, ETH_CHAIN_ID=1)

        async def chain_id():
            return 31337

        client.chain_id = chain_id
        with pytest.raises(BlockchainConfigError, match="refusing to sign"):
            await client.send("0x" + "11" * 20, "0x", "C", "f")

    async def test_rpc_helper_records_errors_as_integration_errors(self):
        client = make_client()
        client._web3()  # binds the semaphore to this loop

        async def failing():
            raise ClientConnectionError("down")

        with pytest.raises(BlockchainUnavailableError):
            await client.rpc("eth_chainId", failing())
        await client.close()
