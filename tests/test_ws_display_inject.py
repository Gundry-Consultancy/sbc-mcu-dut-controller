"""Tests for the v2 WipperSnapper display Add (i8080) builder.

Field numbers follow ws.display in Wippersnapper_Protobuf (#235 + #246):
InterfaceDescriptor{spi=1, i2c=2, ttl_rgb666=3, i8080=4, dsi=5},
I8080PinDescriptor{pin_d0..d7=1..8, cs=9, dc=10, rst=11, write=12, read=13},
and Add has no backlight/power fields.
"""

from __future__ import annotations

from typing import Any

from hil_controller.adapters.ws_display_inject import (
    build_display_add_i8080,
    encode_i8080_pins,
)

DATA_PINS = ["D39", "D40", "D41", "D42", "D45", "D46", "D47", "D48"]


def _decode(buf: bytes) -> list[tuple[int, Any]]:
    """Minimal protobuf wire decoder: [(field, value)] for varint / len fields."""
    out: list[tuple[int, Any]] = []
    i = 0

    def varint() -> int:
        nonlocal i
        shift = val = 0
        while True:
            b = buf[i]
            i += 1
            val |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                return val

    while i < len(buf):
        key = varint()
        field, wt = key >> 3, key & 7
        if wt == 0:
            out.append((field, varint()))
        elif wt == 2:
            n = varint()
            out.append((field, buf[i : i + n]))
            i += n
        else:  # pragma: no cover - builder never emits other wire types
            raise AssertionError(f"unexpected wire type {wt}")
    return out


def _one(fields: list[tuple[int, Any]], num: int) -> Any:
    vals = [v for f, v in fields if f == num]
    assert len(vals) == 1, (num, fields)
    return vals[0]


def _build(**overrides: Any) -> bytes:
    kw: dict[str, Any] = dict(
        name="tft-19-i8080",
        driver="ST7789",
        data_pins=DATA_PINS,
        cs="D6",
        dc="D7",
        rst="D5",
        width=320,
        height=170,
        rotation=1,
        text_size=2,
        status_bar=True,
    )
    kw.update(overrides)
    return build_display_add_i8080(**kw)


def _add_fields(payload: bytes) -> list[tuple[int, Any]]:
    signal = _decode(payload)
    assert [f for f, _ in signal] == [36]  # BrokerToDevice.display
    b2d = _decode(_one(signal, 36))
    assert [f for f, _ in b2d] == [1]  # B2D.add
    return _decode(_one(b2d, 1))


def _i8080_fields(payload: bytes) -> list[tuple[int, Any]]:
    iface = _decode(_one(_add_fields(payload), 5))  # Add.interface_type
    assert [f for f, _ in iface] == [4]  # InterfaceDescriptor.i8080 (not 6)
    return _decode(_one(iface, 4))


def test_i8080_is_interface_descriptor_tag_4() -> None:
    pins = _i8080_fields(_build())
    assert [_one(pins, n).decode() for n in range(1, 9)] == DATA_PINS
    assert _one(pins, 9) == b"D6"
    assert _one(pins, 10) == b"D7"
    assert _one(pins, 11) == b"D5"
    assert not [f for f, _ in pins if f in (12, 13)]  # wr/rd omitted when unset


def test_wr_rd_encoded_as_pin_write_and_pin_read() -> None:
    pins = _i8080_fields(_build(wr="D8", rd="D9"))
    assert _one(pins, 12) == b"D8"  # pin_write
    assert _one(pins, 13) == b"D9"  # pin_read


def test_backlight_and_power_accepted_but_not_encoded() -> None:
    plain = _build(wr="D8", rd="D9")
    with_rails = _build(wr="D8", rd="D9", backlight="D38", power="D15")
    assert with_rails == plain
    add = _add_fields(with_rails)
    assert sorted(f for f, _ in add) == [1, 2, 3, 5, 9]


def test_add_header_and_display_properties() -> None:
    add = _add_fields(_build())
    assert _one(add, 1) == b"tft-19-i8080"
    assert _one(add, 2) == 2  # DisplayClass.TFT
    assert _one(add, 3) == b"ST7789"
    props = _decode(_one(add, 9))
    assert props == [(1, 320), (2, 170), (3, 1), (4, 2), (5, 1)]


def test_encode_i8080_pins_rejects_wrong_data_width() -> None:
    import pytest

    with pytest.raises(ValueError):
        encode_i8080_pins(DATA_PINS[:7], "D6", "D7", "D5")
