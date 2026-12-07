"""Errors raised by the blockchain integration.

Every error carries an HTTP status code and a stable machine-readable code so
the API layer can translate it without inspecting messages.
"""

from __future__ import annotations

from typing import Optional


class BlockchainError(Exception):
    """Base class for all blockchain integration errors."""

    status_code = 502
    code = "BLOCKCHAIN_ERROR"

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        code: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code


class BlockchainDisabledError(BlockchainError):
    """The integration is switched off (BLOCKCHAIN_ENABLED is false)."""

    status_code = 503
    code = "BLOCKCHAIN_DISABLED"


class BlockchainConfigError(BlockchainError):
    """A required contract address, signer, or deployment file is missing."""

    status_code = 503
    code = "BLOCKCHAIN_NOT_CONFIGURED"


class BlockchainUnavailableError(BlockchainError):
    """The RPC endpoint could not be reached or timed out."""

    status_code = 503
    code = "BLOCKCHAIN_UNAVAILABLE"


class BlockchainInputError(BlockchainError):
    """The caller supplied an invalid address, identifier, or amount."""

    status_code = 422
    code = "BLOCKCHAIN_INVALID_INPUT"


class BlockchainNotFoundError(BlockchainError):
    """The requested asset, pool, or transaction does not exist on chain."""

    status_code = 404
    code = "BLOCKCHAIN_NOT_FOUND"


class BlockchainRevertError(BlockchainError):
    """A contract call or simulated transaction reverted."""

    status_code = 409
    code = "BLOCKCHAIN_REVERTED"


class BlockchainTransactionError(BlockchainError):
    """A transaction was rejected, failed on chain, or never confirmed."""

    status_code = 502
    code = "BLOCKCHAIN_TRANSACTION_FAILED"

    def __init__(self, message: str, tx_hash: Optional[str] = None) -> None:
        super().__init__(message)
        self.tx_hash = tx_hash
