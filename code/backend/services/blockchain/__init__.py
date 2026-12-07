"""On-chain integration for the Fluxion protocol contracts."""

from typing import Optional

from .errors import (
    BlockchainConfigError,
    BlockchainDisabledError,
    BlockchainError,
    BlockchainInputError,
    BlockchainNotFoundError,
    BlockchainRevertError,
    BlockchainTransactionError,
    BlockchainUnavailableError,
)
from .service import PREPARE_ACTIONS, BlockchainService

_service: Optional[BlockchainService] = None


def get_blockchain_service() -> BlockchainService:
    """Return the process-wide service, creating it on first use."""
    global _service
    if _service is None:
        _service = BlockchainService()
    return _service


async def reset_blockchain_service() -> None:
    """Close and discard the process-wide service (used by tests)."""
    global _service
    if _service is not None:
        await _service.shutdown()
    _service = None


__all__ = [
    "BlockchainConfigError",
    "BlockchainDisabledError",
    "BlockchainError",
    "BlockchainInputError",
    "BlockchainNotFoundError",
    "BlockchainRevertError",
    "BlockchainService",
    "BlockchainTransactionError",
    "BlockchainUnavailableError",
    "PREPARE_ACTIONS",
    "get_blockchain_service",
    "reset_blockchain_service",
]
