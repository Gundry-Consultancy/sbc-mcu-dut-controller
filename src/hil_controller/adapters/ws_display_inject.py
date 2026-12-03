"""Inject a v2 display Add over protomq ``POST /api/echo`` (i8080 ST7789).

Mirrors :mod:`ws_i2c_inject`: wraps ``ws.display.B2D`` in
``ws.signal.BrokerToDevice`` (field 36) and publishes on
``<io_user>/ws-b2d/<uid>``. The DUT initialises the panel + paints its splash /
status bar on receipt. Field numbers follow the WipperSnapper v2
``display.proto`` (Wippersnapper_Protobuf#235 renumbering + #246):

    signal.BrokerToDevice.display          = 36
    display.B2D{add=1, remove=2, write=3, modify=4}
    display.Add{name=1,type=2,driver=3,panel=4,interface_type=5,config_display=9,
                write=10}
    display.InterfaceDescriptor{spi=1, i2c=2, ttl_rgb666=3, i8080=4, dsi=5}
    display.I8080PinDescriptor{pin_d0=1..pin_d7=8, pin_cs=9, pin_dc=10, pin_rst=11,
                               pin_write=12, pin_read=13}
    display.DisplayProperties{width=1,height=2,rotation=3,text_size=4,status_bar=5}
    display.DisplayClass.TFT               = 2
    display.Write{descriptor=1 (InterfaceDescriptor), content.message=2}

``Add`` carries no backlight or power-rail fields: those are board defines in
the firmware (e.g. GPIO38 / GPIO15 on the LilyGo T-Display-S3). The builder
accepts ``backlight`` / ``power`` for spec compatibility but never encodes them.
"""
from __future__ import annotations

from typing import Any

from hil_controller.adapters.ws_i2c_inject import (
    WsI2cProbeInjector,
    _len_field,
    _vint_field,
)

_SIGNAL_B2D_DISPLAY = 36  # ws.signal.BrokerToDevice.display
_CLASS_TFT = 2            # ws.display.DisplayClass.DISPLAY_CLASS_TFT


def _str_field(field: int, value: str) -> bytes:
    return _len_field(field, value.encode("utf-8"))


def encode_i8080_pins(
    data_pins: list[str],
    cs: str,
    dc: str,
    rst: str,
    wr: str | None = None,
    rd: str | None = None,
) -> bytes:
    """ws.display.I8080PinDescriptor — pin_d0..pin_d7 (1..8), pin_cs(9), dc(10),
    rst(11), pin_write(12), pin_read(13). wr/rd are omitted when not given."""
    if len(data_pins) != 8:
        raise ValueError("i8080 needs exactly 8 data pins")
    b = b""
    for i, pin in enumerate(data_pins, start=1):
        b += _str_field(i, pin)
    b += _str_field(9, cs) + _str_field(10, dc) + _str_field(11, rst)
    if wr:
        b += _str_field(12, wr)
    if rd:
        b += _str_field(13, rd)
    return b


def encode_display_properties(
    width: int, height: int, rotation: int, text_size: int, status_bar: bool
) -> bytes:
    return (
        _vint_field(1, width)
        + _vint_field(2, height)
        + _vint_field(3, rotation)
        + _vint_field(4, text_size)
        + _vint_field(5, 1 if status_bar else 0)
    )


def build_display_add_i8080(
    *,
    name: str,
    driver: str,
    data_pins: list[str],
    cs: str,
    dc: str,
    rst: str,
    width: int,
    height: int,
    rotation: int,
    text_size: int,
    status_bar: bool,
    wr: str | None = None,
    rd: str | None = None,
    backlight: str | None = None,
    power: str | None = None,
) -> bytes:
    """Full ``ws.signal.BrokerToDevice`` bytes carrying a display Add (i8080 TFT).

    ``backlight`` / ``power`` are accepted and ignored: the v2 ``Add`` has no
    such fields (they are board defines in the firmware).
    """
    del backlight, power  # not in the proto any more
    iface = _len_field(  # InterfaceDescriptor.i8080
        4, encode_i8080_pins(data_pins, cs, dc, rst, wr, rd)
    )
    add = (
        _str_field(1, name)                       # Add.name
        + _vint_field(2, _CLASS_TFT)              # Add.type = TFT
        + _str_field(3, driver)                   # Add.driver = "ST7789"
        + _len_field(5, iface)                    # Add.interface_type
        + _len_field(  # Add.config_display
            9, encode_display_properties(width, height, rotation, text_size, status_bar)
        )
    )
    b2d = _len_field(1, add)                      # ws.display.B2D.add
    return _len_field(_SIGNAL_B2D_DISPLAY, b2d)   # ws.signal.BrokerToDevice.display


class WsDisplayInjector(WsI2cProbeInjector):
    """Reuses the i2c injector's echo/checkin/topic plumbing; adds display Add."""

    async def add_display(self, uid: str, payload: bytes) -> dict[str, Any]:
        topic = self.b2d_topic(uid)
        resp = await self._echo(topic, payload)
        return {"topic": topic, "payload_hex": payload.hex(" "), "echo_response": resp}
