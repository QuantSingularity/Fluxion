"""Encoding and unit helpers shared by the blockchain integration."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, List, Optional, Union

from eth_utils import is_address, keccak, to_checksum_address

from .errors import BlockchainInputError

WAD_DECIMALS = 18
ZERO_ADDRESS = "0x" + "00" * 20

_HEX32 = re.compile(r"^0x[0-9a-fA-F]{64}$")
_SYMBOL = re.compile(r"^[A-Za-z0-9._\-/]{1,32}$")
_JSON_SAFE_INT = 2**53 - 1
# A uint256 has 78 digits; leave room for the decimal shift on top of that.
_DECIMAL_PRECISION = 200

Number = Union[str, int, float, Decimal]


def to_address(value: Any, field: str = "address") -> str:
    """Return the EIP-55 checksum form of an address, or raise an input error."""
    if not isinstance(value, str) or not is_address(value):
        raise BlockchainInputError(f"{field} must be a valid 20-byte hex address")
    return to_checksum_address(value)


def is_zero_address(value: Optional[str]) -> bool:
    return value is None or value.lower() == ZERO_ADDRESS


def asset_id_to_bytes32(value: Any, field: str = "asset_id") -> bytes:
    """Convert an asset identifier to bytes32.

    Accepts a 0x-prefixed 32-byte hex string, or a short symbol such as
    ``sBTC`` which is right-padded with zero bytes (the Solidity
    ``bytes32("sBTC")`` convention used by the contracts).
    """
    if not isinstance(value, str):
        raise BlockchainInputError(f"{field} must be a string")
    if _HEX32.fullmatch(value):
        return bytes.fromhex(value[2:])
    if value[:2].lower() == "0x":
        raise BlockchainInputError(
            f"{field} looks like hex but is not exactly 32 bytes (66 characters)"
        )
    if _SYMBOL.fullmatch(value):
        return value.encode("ascii").ljust(32, b"\x00")
    raise BlockchainInputError(
        f"{field} must be a 0x-prefixed 32-byte hex string or a symbol of "
        "at most 32 characters (letters, digits, '.', '_', '-', '/')"
    )


def hex32_to_bytes(value: Any, field: str = "id") -> bytes:
    """Convert a strict 0x-prefixed 32-byte hex string to bytes."""
    if not isinstance(value, str) or not _HEX32.fullmatch(value):
        raise BlockchainInputError(f"{field} must be a 0x-prefixed 32-byte hex string")
    return bytes.fromhex(value[2:])


def bytes32_to_hex(value: Union[bytes, bytearray]) -> str:
    return "0x" + bytes(value).hex()


def bytes32_to_text(value: Union[bytes, bytearray]) -> Optional[str]:
    """Decode a right-padded bytes32 symbol, or None if it is not printable text."""
    raw = bytes(value).rstrip(b"\x00")
    if not raw:
        return None
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    return text if text.isprintable() else None


def to_units(value: Number, decimals: int, field: str = "amount") -> int:
    """Convert a decimal amount (for example ``"1.5"``) to integer base units."""
    if isinstance(value, bool) or value is None:
        raise BlockchainInputError(f"{field} must be a number")
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise BlockchainInputError(f"{field} must be a decimal number")
    if not amount.is_finite():
        raise BlockchainInputError(f"{field} must be a finite number")
    if amount <= 0:
        raise BlockchainInputError(f"{field} must be greater than zero")
    with localcontext() as context:
        context.prec = _DECIMAL_PRECISION
        scaled = amount.scaleb(decimals)
        if scaled != scaled.to_integral_value():
            raise BlockchainInputError(
                f"{field} has more than {decimals} decimal places for this token"
            )
        units = int(scaled)
    if units >= 2**256:
        raise BlockchainInputError(f"{field} is too large")
    return units


def from_units(raw: int, decimals: int = WAD_DECIMALS) -> str:
    """Render integer base units as an exact decimal string."""
    with localcontext() as context:
        context.prec = _DECIMAL_PRECISION
        text = format(Decimal(int(raw)).scaleb(-decimals), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def jsonable(value: Any) -> Any:
    """Convert web3 return values to JSON-safe values.

    Bytes become hex strings, addresses stay checksummed, and integers beyond
    the JavaScript safe range become strings so clients do not lose precision.
    """
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return value if abs(value) <= _JSON_SAFE_INT else str(value)
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, dict) or hasattr(value, "items"):
        return {str(key): jsonable(item) for key, item in dict(value).items()}
    return value


def position_key(asset_id: bytes, user: str) -> bytes:
    """Auction key used by SyntheticLiquidationEngine: keccak(assetId ++ user)."""
    return keccak(asset_id + bytes.fromhex(to_address(user)[2:]))


def clamp_page(limit: int, offset: int, maximum: int = 200) -> List[int]:
    """Validate pagination values and return ``[limit, offset]``."""
    if limit < 1 or limit > maximum:
        raise BlockchainInputError(f"limit must be between 1 and {maximum}")
    if offset < 0:
        raise BlockchainInputError("offset must not be negative")
    return [limit, offset]
