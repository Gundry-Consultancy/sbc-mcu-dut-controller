"""Tests for the v2 WipperSnapper display Add / Write (i8080) builders.

One wire layout per firmware ``src/protos/VERSION`` (see ws_display_inject):

- alpha.1 (api-v2 5fd06d0c13, UAT ecdf1ab): i8080 at InterfaceDescriptor tag 6,
  Add.backlight=11 / Add.power=12, status_bar=5, Write{name=1, message=3}.
- alpha.2 (Protobuf#235): i8080 at tag 4, otherwise as alpha.1.
- alpha.5 (Protobuf#246): i8080 at tag 4, no backlight/power, optional
  status_bar=5, Write{descriptor=1, content.message=2}.
- alpha.6 (Protobuf#247): field 5 is hide_status_bar, and the i8080 interface
  is commented out, so the i8080 builders refuse it. Default is alpha.5.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from hil_controller.adapters.ws_display_inject import (
    DEFAULT_PROTO_LAYOUT,
    I8080_PROTO_LAYOUTS,
    build_display_add_i8080,
    build_display_write_i8080,
    encode_display_properties,
    encode_i8080_pins,
    resolve_proto_layout,
)

DATA_PINS = ["D39", "D40", "D41", "D42", "D45", "D46", "D47", "D48"]
I8080_TAG = {"alpha.1": 6, "alpha.2": 4, "alpha.5": 4}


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
        wr="D8",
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


def _i8080_fields(payload: bytes, tag: int) -> list[tuple[int, Any]]:
    iface = _decode(_one(_add_fields(payload), 5))  # Add.descriptor / interface_type
    assert [f for f, _ in iface] == [tag]
    return _decode(_one(iface, tag))


# --- layout selector --------------------------------------------------------


def test_default_layout_is_protobuf_246() -> None:
    assert DEFAULT_PROTO_LAYOUT == "alpha.5"
    assert resolve_proto_layout(None) == "alpha.5"
    assert resolve_proto_layout("") == "alpha.5"
    assert _build() == _build(proto="alpha.5")
    assert I8080_PROTO_LAYOUTS == ("alpha.1", "alpha.2", "alpha.5")


@pytest.mark.parametrize("proto", ["alpha.6", "pb247", "2.0.0-alpha.6"])
def test_i8080_refused_under_protobuf_247(proto: str) -> None:
    # #247 comments out I8080Descriptor / Descriptor.i8080: no wire encoding exists.
    with pytest.raises(ValueError, match="no i8080 encoding"):
        _build(proto=proto)
    with pytest.raises(ValueError, match="no i8080 encoding"):
        build_display_write_i8080(cs="D6", message="hi", proto=proto)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("alpha.1", "alpha.1"),
        ("ALPHA.2", "alpha.2"),
        ("2.0.0-alpha.5", "alpha.5"),
        ("pb247", "alpha.6"),
        (" alpha.6 ", "alpha.6"),
    ],
)
def test_resolve_proto_layout_aliases(value: str, expected: str) -> None:
    assert resolve_proto_layout(value) == expected


@pytest.mark.parametrize("bad", ["alpha.3", "v2", "246"])
def test_unknown_layout_raises(bad: str) -> None:
    with pytest.raises(ValueError, match="unknown display proto layout"):
        resolve_proto_layout(bad)
    with pytest.raises(ValueError):
        _build(proto=bad)


# --- i8080 descriptor -------------------------------------------------------


@pytest.mark.parametrize("layout", I8080_PROTO_LAYOUTS)
def test_i8080_tag_and_pins_per_layout(layout: str) -> None:
    pins = _i8080_fields(_build(proto=layout, rd="D9"), I8080_TAG[layout])
    assert [_one(pins, n).decode() for n in range(1, 9)] == DATA_PINS
    assert _one(pins, 9) == b"D6"
    assert _one(pins, 10) == b"D7"
    assert _one(pins, 11) == b"D5"
    assert _one(pins, 12) == b"D8"  # pin_write
    assert _one(pins, 13) == b"D9"  # pin_read


@pytest.mark.parametrize("layout", ["alpha.2", "alpha.5"])
def test_wr_rd_omitted_when_unset(layout: str) -> None:
    pins = _i8080_fields(_build(proto=layout, wr=None), 4)
    assert not [f for f, _ in pins if f in (12, 13)]


def test_alpha1_requires_write_strobe() -> None:
    # migrate-api-v2 beginI8080() rejects the Add when pin_write is missing.
    with pytest.raises(ValueError, match="wr"):
        _build(proto="alpha.1", wr=None)


def test_encode_i8080_pins_rejects_wrong_data_width() -> None:
    with pytest.raises(ValueError):
        encode_i8080_pins(DATA_PINS[:7], "D6", "D7", "D5")


# --- backlight / power rails ------------------------------------------------


@pytest.mark.parametrize("layout", ["alpha.1", "alpha.2"])
def test_backlight_and_power_encoded_for_alpha1_alpha2(layout: str) -> None:
    add = _add_fields(_build(proto=layout, backlight="D38", power="D15"))
    assert sorted(f for f, _ in add) == [1, 2, 3, 5, 9, 11, 12]
    backlight = _decode(_one(add, 11))  # BacklightConfig
    assert [f for f, _ in backlight] == [1]  # backlight_digital
    assert _decode(_one(backlight, 1)) == [(1, b"D38")]  # ws.digital.Add{pin}
    assert _decode(_one(add, 12)) == [(1, b"D15")]  # Add.power = ws.digital.Add{pin}


def test_rail_inversion_sets_is_inverted() -> None:
    add = _add_fields(
        _build(
            proto="alpha.1",
            backlight="D38",
            power="D15",
            backlight_inverted=True,
            power_inverted=True,
        )
    )
    assert _decode(_one(_decode(_one(add, 11)), 1)) == [(1, b"D38"), (6, 1)]
    assert _decode(_one(add, 12)) == [(1, b"D15"), (6, 1)]


@pytest.mark.parametrize("layout", ["alpha.1", "alpha.2"])
def test_no_rails_when_not_given(layout: str) -> None:
    add = _add_fields(_build(proto=layout))
    assert sorted(f for f, _ in add) == [1, 2, 3, 5, 9]


@pytest.mark.parametrize("layout", ["alpha.5"])
def test_backlight_and_power_dropped_from_alpha5(layout: str) -> None:
    plain = _build(proto=layout, rd="D9")
    with_rails = _build(proto=layout, rd="D9", backlight="D38", power="D15")
    assert with_rails == plain
    assert sorted(f for f, _ in _add_fields(with_rails)) == [1, 2, 3, 5, 9]


# --- Add header + DisplayProperties / status bar polarity -------------------


@pytest.mark.parametrize("layout", I8080_PROTO_LAYOUTS)
def test_add_header(layout: str) -> None:
    add = _add_fields(_build(proto=layout))
    assert _one(add, 1) == b"tft-19-i8080"
    assert _one(add, 2) == 2  # DisplayClass TFT
    assert _one(add, 3) == b"ST7789"


@pytest.mark.parametrize(
    ("layout", "status_bar", "field5"),
    [
        # alpha.1/alpha.2: plain bool status_bar (absent = false = hidden).
        ("alpha.1", True, [1]),
        ("alpha.1", False, [0]),
        ("alpha.2", True, [1]),
        ("alpha.2", False, [0]),
        # alpha.5 (#246 0b22433): also plain bool status_bar, sent either way.
        ("alpha.5", True, [1]),
        ("alpha.5", False, [0]),
    ],
)
def test_status_bar_polarity_per_layout(
    layout: str, status_bar: bool, field5: list[int]
) -> None:
    props = _decode(_one(_add_fields(_build(proto=layout, status_bar=status_bar)), 9))
    assert [v for f, v in props if f in (1, 2, 3, 4)] == [320, 170, 1, 2]
    assert [v for f, v in props if f == 5] == field5


@pytest.mark.parametrize(("status_bar", "field5"), [(True, []), (False, [1])])
def test_protobuf_247_hide_status_bar_polarity(status_bar: bool, field5: list[int]) -> None:
    # F-4: #247 field 5 is hide_status_bar (true = hide). Showing the bar = field
    # absent, so a #247 display Add (SPI/I2C) never hides the bar by accident.
    props = _decode(encode_display_properties(320, 170, 1, 2, status_bar, proto="alpha.6"))
    assert [v for f, v in props if f in (1, 2, 3, 4)] == [320, 170, 1, 2]
    assert [v for f, v in props if f == 5] == field5


# --- Write ------------------------------------------------------------------


@pytest.mark.parametrize("layout", ["alpha.1", "alpha.2"])
def test_write_by_name_for_alpha1_alpha2(layout: str) -> None:
    sig = build_display_write_i8080(cs="D6", message="hi", name="tft", proto=layout)
    b2d = _decode(_one(_decode(sig), 36))
    assert [f for f, _ in b2d] == [3]  # B2D.write
    assert _decode(_one(b2d, 3)) == [(1, b"tft"), (3, b"hi")]


def test_write_by_name_needs_name() -> None:
    with pytest.raises(ValueError, match="name"):
        build_display_write_i8080(cs="D6", message="hi", proto="alpha.1")


@pytest.mark.parametrize("layout", ["alpha.5"])
def test_write_by_descriptor_for_alpha5(layout: str) -> None:
    sig = build_display_write_i8080(cs="D6", message="hi", name="tft", proto=layout)
    write = _decode(_one(_decode(_one(_decode(sig), 36)), 3))
    assert [f for f, _ in write] == [1, 2]
    assert _one(write, 2) == b"hi"
    descriptor = _decode(_one(write, 1))
    assert [f for f, _ in descriptor] == [4]  # i8080
    assert _decode(_one(descriptor, 4)) == [(9, b"D6")]  # pin_cs only


# --- inject_protobuf stage --------------------------------------------------


def _stage_ctx(lines: list[str]) -> Any:
    from hil_controller.adapters.bench_stages import BenchContext
    from hil_controller.adapters.flashers.base import Artifact

    transport = AsyncMock()
    return BenchContext(
        dut_transport=transport,
        hub_transport=transport,
        flash_serial_port="/dev/ttyACM0",
        artifact=Artifact(path="/tmp/combined.bin", kind="combined_bin", offset=0),
        emit=lines.append,
        protomq_host="127.0.0.1",
        protomq_port=1884,
        protomq_uid="dut",
    )


def _stage(proto: str | None = None, where: str = "params") -> dict[str, Any]:
    params: dict[str, Any] = {
        "data_pins": DATA_PINS, "cs": "D6", "dc": "D7", "rst": "D5", "wr": "D8",
    }
    stage: dict[str, Any] = {"type": "inject_protobuf", "kind": "display_add_i8080"}
    if proto is not None:
        (params if where == "params" else stage)["proto"] = proto
    stage["params"] = params
    return stage


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("proto", "where", "layout"),
    [
        (None, "params", "alpha.5"),
        ("alpha.1", "params", "alpha.1"),
        ("alpha.5", "stage", "alpha.5"),
    ],
)
async def test_stage_logs_and_uses_layout(monkeypatch, proto, where, layout) -> None:
    import hil_controller.adapters.ws_i2c_inject as module
    from hil_controller.adapters.bench_stages import run_stages

    injector = AsyncMock()
    injector.b2d_topic = MagicMock(return_value="hil/ws-b2d/dut")
    monkeypatch.setattr(module, "WsI2cProbeInjector", lambda **kw: injector)
    lines: list[str] = []
    await run_stages([_stage(proto, where)], _stage_ctx(lines))
    assert any(f"proto={layout}" in ln for ln in lines), lines
    sent = injector._echo.await_args.args[1]
    expected = build_display_add_i8080(
        name="tft-i8080", driver="ST7789", data_pins=DATA_PINS, cs="D6", dc="D7",
        rst="D5", wr="D8", width=320, height=170, rotation=1, text_size=2,
        status_bar=True, proto=layout,
    )
    assert sent == expected


@pytest.mark.asyncio
async def test_stage_unknown_layout_is_stage_error(monkeypatch) -> None:
    import hil_controller.adapters.ws_i2c_inject as module
    from hil_controller.adapters.bench_stages import StageError, run_stages

    monkeypatch.setattr(module, "WsI2cProbeInjector", lambda **kw: AsyncMock())
    with pytest.raises(StageError, match="unknown display proto layout"):
        await run_stages([_stage("alpha.9")], _stage_ctx([]))


@pytest.mark.asyncio
async def test_stage_refuses_i8080_under_protobuf_247(monkeypatch) -> None:
    import hil_controller.adapters.ws_i2c_inject as module
    from hil_controller.adapters.bench_stages import StageError, run_stages

    injector = AsyncMock()
    monkeypatch.setattr(module, "WsI2cProbeInjector", lambda **kw: injector)
    with pytest.raises(StageError, match="no i8080 encoding"):
        await run_stages([_stage("alpha.6")], _stage_ctx([]))
    injector._echo.assert_not_awaited()
