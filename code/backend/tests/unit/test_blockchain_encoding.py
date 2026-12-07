from decimal import Decimal

import pytest
from eth_utils import keccak
from services.blockchain.encoding import (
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
from services.blockchain.errors import BlockchainInputError

ADDRESS = "0x" + "ab" * 20


class TestAssetIds:
    def test_symbol_is_right_padded_like_solidity_bytes32(self):
        value = asset_id_to_bytes32("sBTC")
        assert len(value) == 32
        assert value == b"sBTC" + b"\x00" * 28

    def test_hex_round_trip(self):
        original = "0x" + "12" * 32
        assert bytes32_to_hex(asset_id_to_bytes32(original)) == original

    @pytest.mark.parametrize("bad", ["", "has space", "x" * 33, "0x1234", 7, None])
    def test_invalid_identifiers_are_rejected(self, bad):
        with pytest.raises(BlockchainInputError):
            asset_id_to_bytes32(bad)

    def test_text_decoding(self):
        assert bytes32_to_text(b"sBTC".ljust(32, b"\x00")) == "sBTC"
        assert bytes32_to_text(b"\x00" * 32) is None
        assert bytes32_to_text(bytes([0xFF]) * 32) is None
        assert bytes32_to_text(b"a\x01b".ljust(32, b"\x00")) is None

    def test_hex32_requires_full_hex(self):
        assert hex32_to_bytes("0x" + "00" * 32) == b"\x00" * 32
        with pytest.raises(BlockchainInputError):
            hex32_to_bytes("sBTC")


class TestAddresses:
    def test_checksum_is_applied(self):
        result = to_address(ADDRESS)
        assert result != ADDRESS or result == ADDRESS.lower() is False
        assert result.lower() == ADDRESS

    @pytest.mark.parametrize("bad", ["0x1234", "nonsense", "", None, 12])
    def test_invalid_addresses_are_rejected(self, bad):
        with pytest.raises(BlockchainInputError):
            to_address(bad)

    def test_zero_address_detection(self):
        assert is_zero_address(None)
        assert is_zero_address("0x" + "00" * 20)
        assert not is_zero_address(ADDRESS)


class TestUnits:
    def test_decimal_strings_convert_exactly(self):
        assert to_units("1.5", 18) == 15 * 10**17
        assert to_units("0.000000000000000001", 18) == 1
        assert to_units(2, 6) == 2_000_000
        assert to_units(Decimal("0.25"), 2) == 25

    @pytest.mark.parametrize(
        "bad", ["0", "-1", "abc", "", "NaN", "Infinity", True, None, "0.0000001"]
    )
    def test_invalid_amounts_are_rejected(self, bad):
        decimals = 6 if bad == "0.0000001" else 18
        with pytest.raises(BlockchainInputError):
            to_units(bad, decimals)

    def test_too_many_decimal_places_names_the_limit(self):
        with pytest.raises(BlockchainInputError, match="6 decimal places"):
            to_units("1.0000001", 6)

    def test_overflow_is_rejected(self):
        with pytest.raises(BlockchainInputError, match="too large"):
            to_units(str(2**256), 0)

    @pytest.mark.parametrize(
        "raw, decimals, expected",
        [
            (0, 18, "0"),
            (10**18, 18, "1"),
            (15 * 10**17, 18, "1.5"),
            (1, 18, "0.000000000000000001"),
            (123456789, 6, "123.456789"),
            (5000, 2, "50"),
        ],
    )
    def test_from_units_is_exact(self, raw, decimals, expected):
        assert from_units(raw, decimals) == expected

    def test_large_amounts_keep_every_digit(self):
        # More than 28 significant digits would be rounded by default Decimal math.
        raw = 123456789012345678901234567890123456789
        text = from_units(raw, 18)
        assert text == "123456789012345678901.234567890123456789"
        assert to_units(text, 18) == raw
        assert from_units(2**256 - 1, 18).replace(".", "") == str(2**256 - 1)

    def test_round_trip(self):
        for text in ("0.1", "12345.6789", "0.000000000000000001"):
            assert from_units(to_units(text, 18), 18) == text


class TestJsonable:
    def test_bytes_become_hex(self):
        assert jsonable(b"\x01\x02") == "0x0102"

    def test_large_integers_become_strings(self):
        assert jsonable(2**53 - 1) == 2**53 - 1
        assert jsonable(2**53) == str(2**53)
        assert jsonable(-(2**60)) == str(-(2**60))

    def test_nested_values(self):
        value = {"a": [b"\xff", 5], "b": (2**70, None, True)}
        assert jsonable(value) == {"a": ["0xff", 5], "b": [str(2**70), None, True]}

    def test_floats_are_left_alone(self):
        assert jsonable(1.5) == 1.5


def test_position_key_matches_solidity_packing():
    asset = b"sBTC".ljust(32, b"\x00")
    expected = keccak(asset + bytes.fromhex(ADDRESS[2:]))
    assert position_key(asset, ADDRESS) == expected


def test_clamp_page():
    assert clamp_page(10, 0) == [10, 0]
    for limit, offset in ((0, 0), (201, 0), (10, -1)):
        with pytest.raises(BlockchainInputError):
            clamp_page(limit, offset)
