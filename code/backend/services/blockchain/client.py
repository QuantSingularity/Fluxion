"""Async JSON-RPC client for the Fluxion protocol contracts.

This module owns everything that touches the network: connection handling,
error translation, log queries, transaction preparation, and signing. The
domain logic that decides *what* to read or send lives in ``service.py``.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Mapping, Optional

from aiohttp import ClientError, ClientTimeout
from eth_account import Account
from web3 import AsyncHTTPProvider, AsyncWeb3
from web3.exceptions import (
    BadFunctionCallOutput,
    ContractLogicError,
    ProviderConnectionError,
    TimeExhausted,
    TransactionNotFound,
    Web3Exception,
    Web3RPCError,
)

from .contracts import load_abi
from .encoding import to_address
from .errors import (
    BlockchainConfigError,
    BlockchainError,
    BlockchainRevertError,
    BlockchainTransactionError,
    BlockchainUnavailableError,
)
from .metrics import LATEST_BLOCK, RPC_LATENCY, RPC_REQUESTS, TRANSACTIONS

_GAS_STRATEGY_MULTIPLIER = {"low": 0.9, "medium": 1.0, "high": 1.25}
_DEFAULT_PRIORITY_FEE = 10**9
MAX_CONCURRENT_REQUESTS = 16


def to_hex(value: Any) -> str:
    """Render hash-like values as 0x-prefixed lowercase hex."""
    text = value.hex() if hasattr(value, "hex") else str(value)
    return text if text.startswith("0x") else "0x" + text


def map_exception(exc: BaseException) -> BlockchainError:
    """Translate web3, aiohttp, and OS errors into integration errors."""
    if isinstance(exc, BlockchainError):
        return exc
    if isinstance(exc, ContractLogicError):
        reason = getattr(exc, "message", None) or str(exc)
        return BlockchainRevertError(reason)
    if isinstance(exc, BadFunctionCallOutput):
        return BlockchainConfigError(
            "no contract is deployed at the configured address, or it does not "
            "match the expected ABI"
        )
    if isinstance(exc, TimeExhausted):
        return BlockchainTransactionError(
            "timed out waiting for the transaction to be mined"
        )
    if isinstance(exc, Web3RPCError):
        message = str(getattr(exc, "message", "") or exc)
        if "revert" in message.lower():
            return BlockchainRevertError(message)
        return BlockchainTransactionError(message)
    if isinstance(
        exc,
        (asyncio.TimeoutError, ClientError, ConnectionError, OSError)
        + (ProviderConnectionError,),
    ):
        return BlockchainUnavailableError(
            f"RPC endpoint unavailable ({type(exc).__name__})"
        )
    if isinstance(exc, Web3Exception):
        return BlockchainError(f"{type(exc).__name__}: {exc}")
    return BlockchainError(f"unexpected blockchain error ({type(exc).__name__})")


class ChainClient:
    """Thin async wrapper over ``AsyncWeb3`` bound to the configured RPC."""

    def __init__(self, settings: Any) -> None:
        self._settings = settings
        self._w3: Optional[AsyncWeb3] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._chain_id: Optional[int] = None
        self._nonce_lock: Optional[asyncio.Lock] = None
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._account = None
        key = getattr(settings, "BLOCKCHAIN_PRIVATE_KEY", None)
        if key:
            self._account = Account.from_key(key)

    # ------------------------------------------------------------------ setup

    @property
    def signer_address(self) -> Optional[str]:
        return self._account.address if self._account is not None else None

    def _web3(self) -> AsyncWeb3:
        """Return a Web3 instance bound to the running event loop.

        aiohttp sessions cannot cross event loops, so the instance is rebuilt
        if the loop changes (for example between test clients).
        """
        loop = asyncio.get_running_loop()
        if self._w3 is None or self._loop is not loop:
            provider = AsyncHTTPProvider(
                self._settings.ETH_RPC_URL,
                request_kwargs={
                    "timeout": ClientTimeout(
                        total=self._settings.BLOCKCHAIN_REQUEST_TIMEOUT
                    )
                },
            )
            self._w3 = AsyncWeb3(provider)
            self._loop = loop
            self._nonce_lock = asyncio.Lock()
            self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        return self._w3

    async def close(self) -> None:
        """Close the HTTP sessions web3 cached for this client.

        ``AsyncHTTPProvider`` does not implement ``disconnect``; its sessions
        sit in a private cache, so they are closed explicitly here.
        """
        w3, self._w3 = self._w3, None
        if w3 is None:
            return
        manager = getattr(w3.provider, "_request_session_manager", None)
        cache = getattr(manager, "session_cache", None)
        sessions = list(getattr(cache, "_data", {}).values()) if cache else []
        for session in sessions:
            try:
                if not session.closed:
                    await session.close()
            except Exception:
                pass

    async def rpc(self, method: str, awaitable: Any) -> Any:
        """Await an RPC coroutine with metrics and error translation."""
        started = time.perf_counter()
        try:
            assert self._semaphore is not None
            async with self._semaphore:
                result = await awaitable
        except Exception as exc:
            RPC_REQUESTS.labels(method, "error").inc()
            raise map_exception(exc) from exc
        finally:
            RPC_LATENCY.labels(method).observe(time.perf_counter() - started)
        RPC_REQUESTS.labels(method, "ok").inc()
        return result

    # ------------------------------------------------------------------ reads

    async def chain_id(self) -> int:
        if self._chain_id is None:
            self._chain_id = int(
                await self.rpc("eth_chainId", self._web3().eth.chain_id)
            )
        return self._chain_id

    async def block_number(self) -> int:
        number = int(await self.rpc("eth_blockNumber", self._web3().eth.block_number))
        LATEST_BLOCK.set(number)
        return number

    async def latest_block(self) -> Mapping[str, Any]:
        return await self.rpc(
            "eth_getBlockByNumber", self._web3().eth.get_block("latest")
        )

    async def get_code(self, address: str) -> bytes:
        code = await self.rpc(
            "eth_getCode", self._web3().eth.get_code(to_address(address))
        )
        return bytes(code)

    async def get_balance(self, address: str) -> int:
        return int(
            await self.rpc(
                "eth_getBalance", self._web3().eth.get_balance(to_address(address))
            )
        )

    def contract(self, name: str, address: str) -> Any:
        return self._web3().eth.contract(
            address=to_address(address), abi=load_abi(name)
        )

    async def call(self, function: Any) -> Any:
        """Execute a read-only contract function."""
        return await self.rpc(function.fn_name, function.call())

    async def get_logs(
        self,
        contract: Any,
        event_name: str,
        from_block: int,
        to_block: int,
        argument_filters: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
        newest_first: bool = False,
    ) -> List[Any]:
        """Fetch event logs in fixed-size block windows.

        Windows keep each ``eth_getLogs`` request within provider limits. With
        ``newest_first`` the scan starts at ``to_block`` and stops as soon as
        ``limit`` logs have been collected.
        """
        event = getattr(contract.events, event_name)
        chunk = self._settings.BLOCKCHAIN_LOG_CHUNK_SIZE
        windows = []
        start = from_block
        while start <= to_block:
            end = min(start + chunk - 1, to_block)
            windows.append((start, end))
            start = end + 1
        if newest_first:
            windows.reverse()
        logs: List[Any] = []
        for low, high in windows:
            batch = await self.rpc(
                "eth_getLogs",
                event.get_logs(
                    from_block=low,
                    to_block=high,
                    argument_filters=argument_filters,
                ),
            )
            batch = sorted(
                batch,
                key=lambda item: (item["blockNumber"], item["logIndex"]),
                reverse=newest_first,
            )
            logs.extend(batch)
            if limit is not None and len(logs) >= limit:
                break
        return logs[:limit] if limit is not None else logs

    async def get_receipt(self, tx_hash: str) -> Optional[Mapping[str, Any]]:
        try:
            return await self._web3().eth.get_transaction_receipt(tx_hash)
        except TransactionNotFound:
            return None
        except Exception as exc:
            raise map_exception(exc) from exc

    async def get_transaction(self, tx_hash: str) -> Optional[Mapping[str, Any]]:
        try:
            return await self._web3().eth.get_transaction(tx_hash)
        except TransactionNotFound:
            return None
        except Exception as exc:
            raise map_exception(exc) from exc

    # ----------------------------------------------------------- transactions

    async def _fee_fields(self) -> Dict[str, int]:
        """Choose fee fields from the latest block, honouring MAX_GAS_PRICE."""
        w3 = self._web3()
        multiplier = _GAS_STRATEGY_MULTIPLIER.get(
            str(self._settings.GAS_PRICE_STRATEGY).lower(), 1.0
        )
        cap = int(self._settings.MAX_GAS_PRICE) * 10**9
        block = await self.latest_block()
        base_fee = block.get("baseFeePerGas")
        if base_fee is not None:
            try:
                tip = int(
                    await self.rpc("eth_maxPriorityFeePerGas", w3.eth.max_priority_fee)
                )
            except BlockchainError:
                tip = _DEFAULT_PRIORITY_FEE
            tip = int(tip * multiplier)
            max_fee = int(base_fee) * 2 + tip
            if max_fee > cap:
                raise BlockchainTransactionError(
                    f"network fee exceeds MAX_GAS_PRICE ({self._settings.MAX_GAS_PRICE} gwei)"
                )
            return {"maxFeePerGas": max_fee, "maxPriorityFeePerGas": tip}
        gas_price = int(
            int(await self.rpc("eth_gasPrice", w3.eth.gas_price)) * multiplier
        )
        if gas_price > cap:
            raise BlockchainTransactionError(
                f"gas price exceeds MAX_GAS_PRICE ({self._settings.MAX_GAS_PRICE} gwei)"
            )
        return {"gasPrice": gas_price}

    async def prepare(
        self,
        to: str,
        data: str,
        sender: str,
        value: int = 0,
        simulate: bool = True,
    ) -> Dict[str, Any]:
        """Build an unsigned transaction.

        With ``simulate`` the call is dry-run through ``eth_estimateGas``, so a
        transaction that would revert is reported here instead of on chain.
        """
        w3 = self._web3()
        tx: Dict[str, Any] = {
            "from": to_address(sender, "sender"),
            "to": to_address(to),
            "data": data,
            "value": value,
            "chainId": await self.chain_id(),
        }
        tx["nonce"] = int(
            await self.rpc(
                "eth_getTransactionCount",
                w3.eth.get_transaction_count(tx["from"], "pending"),
            )
        )
        tx.update(await self._fee_fields())
        if simulate:
            estimate = await self.rpc("eth_estimateGas", w3.eth.estimate_gas(dict(tx)))
            tx["gas"] = int(
                int(estimate) * self._settings.BLOCKCHAIN_GAS_LIMIT_MULTIPLIER
            )
        return tx

    async def send(
        self,
        to: str,
        data: str,
        contract_label: str,
        function_label: str,
        value: int = 0,
    ) -> Mapping[str, Any]:
        """Sign with the configured key, broadcast, and wait for the receipt."""
        if self._account is None:
            raise BlockchainConfigError(
                "BLOCKCHAIN_PRIVATE_KEY is not configured; this operation needs a signer"
            )
        expected = int(self._settings.ETH_CHAIN_ID)
        actual = await self.chain_id()
        if expected != actual:
            raise BlockchainConfigError(
                f"the RPC reports chain id {actual} but ETH_CHAIN_ID is {expected}; "
                "refusing to sign"
            )
        w3 = self._web3()
        assert self._nonce_lock is not None
        async with self._nonce_lock:
            tx = await self.prepare(to, data, self._account.address, value)
            signed = self._account.sign_transaction(tx)
            tx_hash = await self.rpc(
                "eth_sendRawTransaction",
                w3.eth.send_raw_transaction(signed.raw_transaction),
            )
        label = (contract_label, function_label)
        try:
            receipt = await self.rpc(
                "eth_getTransactionReceipt",
                w3.eth.wait_for_transaction_receipt(
                    tx_hash,
                    timeout=self._settings.BLOCKCHAIN_TX_TIMEOUT,
                    poll_latency=0.25,
                ),
            )
            await self._wait_for_confirmations(receipt, to_hex(tx_hash))
        except BlockchainTransactionError as exc:
            TRANSACTIONS.labels(*label, "timeout").inc()
            exc.tx_hash = exc.tx_hash or to_hex(tx_hash)
            raise
        if int(receipt["status"]) != 1:
            TRANSACTIONS.labels(*label, "reverted").inc()
            raise BlockchainTransactionError(
                "transaction reverted on chain", tx_hash=to_hex(tx_hash)
            )
        TRANSACTIONS.labels(*label, "success").inc()
        return receipt

    async def _wait_for_confirmations(
        self, receipt: Mapping[str, Any], tx_hash: str
    ) -> None:
        required = int(self._settings.BLOCKCHAIN_CONFIRMATIONS)
        if required <= 1:
            return
        target = int(receipt["blockNumber"]) + required - 1
        deadline = time.monotonic() + self._settings.BLOCKCHAIN_TX_TIMEOUT
        while await self.block_number() < target:
            if time.monotonic() > deadline:
                raise BlockchainTransactionError(
                    "timed out waiting for confirmations", tx_hash=tx_hash
                )
            await asyncio.sleep(0.5)
