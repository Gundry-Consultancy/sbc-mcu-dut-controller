"""Inject a v2 display Add / Write over protomq ``POST /api/echo`` (i8080 ST7789).

Mirrors :mod:`ws_i2c_inject`: wraps ``ws.display.B2D`` in
``ws.signal.BrokerToDevice`` (field 36) and publishes on
``<io_user>/ws-b2d/<uid>``. The DUT initialises the panel + paints its splash /
status bar on receipt.

The WipperSnapper v2 ``display.proto`` has changed shape several times, and the
controller cannot tell from the outside which one a flashed firmware speaks.
The caller picks the layout with ``proto``, named after the firmware's
``src/protos/VERSION`` (Wippersnapper_Protobuf ``VERSION``):

- ``alpha.1``: ``api-v2`` 5fd06d0c13 (firmware ``migrate-api-v2`` 317d8807,
  UAT #1114 ``ecdf1ab``). i8080 at tag 6; ``Add.backlight`` (11) / ``Add.power``
  (12); field 5 ``status_bar`` (proto3 bool); ``Write{name=1, message=3}``.
- ``alpha.2``: Protobuf#235 (firmware #1170). i8080 at tag 4; otherwise as
  alpha.1.
- ``alpha.5`` (**default**): Protobuf#246 (firmware #1191, the LilyGo
  T-Display-S3 build in use). i8080 at tag 4; no backlight / power in Add;
  field 5 plain ``bool status_bar`` (proto3, absent = false = hidden; #246
  head ``0b22433``);
  ``Write{descriptor=1, content.message=2}``.
- ``alpha.6``: Protobuf#247 (``api-v2-display-cleanup``), merged to ``api-v2``
  as ``7e536f8`` (PR head ``462a34f``). Field 5 becomes
  ``optional bool hide_status_bar`` (inverted; absent = shown). **#247 comments out the
  board-fixed interfaces** (``TtlRgb666Descriptor``, ``I8080Descriptor``,
  ``DsiDescriptor``; ``Descriptor`` tags 3/4/5) until a later protobuf PR
  reintroduces them as a repeated pin list, so there is **no i8080 encoding**
  under alpha.6: the i8080 builders raise ``ValueError`` (a ``StageError`` in
  the stage). :func:`encode_display_properties` still supports alpha.6 for
  the SPI/I2C display Adds that #247 keeps.

Tags common to the i8080 layouts (names as in #247):

    signal.BrokerToDevice.display          = 36
    display.B2D{add=1, remove=2, write=3, modify=4}
    display.Add{name=1, type=2, driver=3, panel=4, descriptor=5 (alpha.1/2:
                interface_type), config_display=9, write=10}
    display.Descriptor{spi=1, i2c=2, ttl_rgb666=3, i8080=4, dsi=5}   (alpha.2-5;
                       alpha.6 keeps only spi=1, i2c=2)
    display.I8080Descriptor{pin_d0=1..pin_d7=8, pin_cs=9, pin_dc=10, pin_rst=11,
                            pin_write=12, pin_read=13}
    display.DisplayProperties{width=1, height=2, rotation=3, text_size=4, [5]}
    display.DisplayClass.DC_TFT            = 2

alpha.1/alpha.2 ``Add.backlight`` (11) is ``BacklightConfig{backlight_digital=1:
ws.digital.Add{pin=1, is_inverted=6}}`` and ``Add.power`` (12) is
``ws.digital.Add{pin=1, is_inverted=6}``; the firmware reads only ``pin`` and
``is_inverted`` from either. From alpha.5 on, backlight and panel power are board
defines in the firmware (GPIO38 / GPIO15 on the LilyGo T-Display-S3), so the
builder accepts ``backlight`` / ``power`` for spec compatibility and drops them.

Status bar: callers always pass ``status_bar`` (True = show). alpha.1/alpha.2
send ``5 = 1/0``; alpha.5 (also a plain ``bool``) sends it explicitly too;
alpha.6 (``hide_status_bar``) omits field 5 when the bar is wanted and sends
``5 = 1`` only to hide it, so a bar is never hidden by accident.
"""
from __future__ import annotations

from typing import Any

from hil_controller.adapters.ws_i2c_inject import (
    WsI2cProbeInjector,
    _len_field,
    _vint_field,
)

_SIGNAL_B2D_DISPLAY = 36  # ws.signal.BrokerToDevice.display
_CLASS_TFT = 2            # ws.display.DisplayClass.DC_TFT

PROTO_LAYOUTS: tuple[str, ...] = ("alpha.1", "alpha.2", "alpha.5", "alpha.6")
#: Layouts that can carry an i8080 display (#247 / alpha.6 comments it out).
I8080_PROTO_LAYOUTS: tuple[str, ...] = ("alpha.1", "alpha.2", "alpha.5")
DEFAULT_PROTO_LAYOUT = "alpha.5"  # Wippersnapper_Protobuf#246, firmware #1191
_PROTO_ALIASES = {
    "2.0.0-alpha.1": "alpha.1",
    "2.0.0-alpha.2": "alpha.2",
    "2.0.0-alpha.5": "alpha.5",
    "2.0.0-alpha.6": "alpha.6",
    "pb235": "alpha.2",
    "pb246": "alpha.5",
    "pb247": "alpha.6",
}


def resolve_proto_layout(proto: str | None) -> str:
    """Normalise a ``proto`` selector; ``None``/empty gives the default (alpha.5).

    Raises ``ValueError`` for an unknown value so a typo never silently sends
    the wrong wire layout.
    """
    if proto is None or str(proto).strip() == "":
        return DEFAULT_PROTO_LAYOUT
    key = str(proto).strip().lower()
    key = _PROTO_ALIASES.get(key, key)
    if key not in PROTO_LAYOUTS:
        raise ValueError(
            f"unknown display proto layout {proto!r}; expected one of "
            f"{', '.join(PROTO_LAYOUTS)} (default {DEFAULT_PROTO_LAYOUT})"
        )
    return key


def resolve_i8080_layout(proto: str | None) -> str:
    """:func:`resolve_proto_layout`, refusing layouts with no i8080 encoding."""
    layout = resolve_proto_layout(proto)
    if layout not in I8080_PROTO_LAYOUTS:
        raise ValueError(
            f"display proto {layout} (Wippersnapper_Protobuf#247) has no i8080 encoding: "
            "#247 comments out I8080Descriptor / Descriptor.i8080 (tag 4) until a later "
            "protobuf PR reintroduces parallel interfaces; use proto "
            f"{' / '.join(I8080_PROTO_LAYOUTS)} for firmware that still has i8080 "
            f"(default {DEFAULT_PROTO_LAYOUT})"
        )
    return layout


def _i8080_tag(layout: str) -> int:
    # alpha.1 InterfaceDescriptor{spi_epd=2, spi_tft=3, i2c=4, ..., i8080=6};
    # #235 onwards Descriptor{spi=1, i2c=2, ttl_rgb666=3, i8080=4, dsi=5}.
    return 6 if layout == "alpha.1" else 4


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
    """ws.display.I8080Descriptor — pin_d0..pin_d7 (1..8), pin_cs(9), dc(10),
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
    width: int,
    height: int,
    rotation: int,
    text_size: int,
    status_bar: bool,
    proto: str | None = None,
) -> bytes:
    """ws.display.DisplayProperties for the chosen layout.

    ``status_bar`` is always "show the bar?". Field 5 is ``status_bar`` up to
    alpha.5 and ``hide_status_bar`` from alpha.6 (#247), so its encoding flips.
    """
    layout = resolve_proto_layout(proto)
    b = (
        _vint_field(1, width)
        + _vint_field(2, height)
        + _vint_field(3, rotation)
        + _vint_field(4, text_size)
    )
    if layout == "alpha.6":
        if not status_bar:
            b += _vint_field(5, 1)  # hide_status_bar = true
    else:
        # alpha.1/2/5 plain bool (absent = false = hidden), so always send
        # an explicit 1/0.
        b += _vint_field(5, 1 if status_bar else 0)
    return b


def _encode_digital_add(pin: str, inverted: bool) -> bytes:
    """ws.digital.Add{pin=1, is_inverted=6} (alpha.1/alpha.2 rails)."""
    b = _str_field(1, pin)
    if inverted:
        b += _vint_field(6, 1)
    return b


def encode_i8080_descriptor(
    data_pins: list[str],
    cs: str,
    dc: str,
    rst: str,
    wr: str | None = None,
    rd: str | None = None,
    proto: str | None = None,
) -> bytes:
    """ws.display.Descriptor (alpha.1: InterfaceDescriptor) carrying the i8080 arm."""
    layout = resolve_i8080_layout(proto)
    return _len_field(_i8080_tag(layout), encode_i8080_pins(data_pins, cs, dc, rst, wr, rd))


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
    backlight_inverted: bool = False,
    power_inverted: bool = False,
    proto: str | None = None,
) -> bytes:
    """Full ``ws.signal.BrokerToDevice`` bytes carrying a display Add (i8080 TFT).

    ``proto`` selects the wire layout (see the module docstring); default
    ``alpha.5`` (Protobuf#246). ``alpha.6`` (#247) raises ``ValueError``: it has
    no i8080 arm. ``backlight`` / ``power`` are encoded only for alpha.1/alpha.2;
    later layouts have no such fields.
    """
    layout = resolve_i8080_layout(proto)
    if layout == "alpha.1" and not wr:
        # migrate-api-v2 beginI8080() rejects wr < 0 ("Invalid i8080 control pins!").
        raise ValueError("proto alpha.1 firmware needs the i8080 write strobe pin (wr)")
    iface = encode_i8080_descriptor(data_pins, cs, dc, rst, wr, rd, proto=layout)
    add = (
        _str_field(1, name)                       # Add.name
        + _vint_field(2, _CLASS_TFT)              # Add.type = DC_TFT
        + _str_field(3, driver)                   # Add.driver = "ST7789"
        + _len_field(5, iface)                    # Add.descriptor / interface_type
        + _len_field(  # Add.config_display
            9,
            encode_display_properties(
                width, height, rotation, text_size, status_bar, proto=layout
            ),
        )
    )
    if layout in ("alpha.1", "alpha.2"):
        if backlight:
            # Add.backlight = BacklightConfig{backlight_digital=1}
            add += _len_field(
                11, _len_field(1, _encode_digital_add(backlight, backlight_inverted))
            )
        if power:
            add += _len_field(12, _encode_digital_add(power, power_inverted))  # Add.power
    b2d = _len_field(1, add)                      # ws.display.B2D.add
    return _len_field(_SIGNAL_B2D_DISPLAY, b2d)   # ws.signal.BrokerToDevice.display


def build_display_write_i8080(
    *,
    cs: str,
    message: str,
    name: str = "",
    proto: str | None = None,
) -> bytes:
    """``ws.signal.BrokerToDevice`` bytes carrying a text Write to an i8080 display.

    alpha.1/alpha.2: ``Write{name=1, message=3}`` (the firmware looks the display
    up by name). alpha.5: ``Write{descriptor=1, content.message=2}``; the
    firmware matches i8080 displays on ``pin_cs`` only, so the descriptor carries
    just ``{i8080=4 {pin_cs=9}}``. alpha.6 (#247) raises: no i8080 arm.
    """
    layout = resolve_i8080_layout(proto)
    if layout in ("alpha.1", "alpha.2"):
        if not name:
            raise ValueError(f"proto {layout} Write is keyed by display name")
        write = _str_field(1, name) + _str_field(3, message)
    else:
        descriptor = _len_field(4, _str_field(9, cs))
        write = _len_field(1, descriptor) + _str_field(2, message)
    return _len_field(_SIGNAL_B2D_DISPLAY, _len_field(3, write))  # B2D.write = 3


class WsDisplayInjector(WsI2cProbeInjector):
    """Reuses the i2c injector's echo/checkin/topic plumbing; adds display Add."""

    async def add_display(self, uid: str, payload: bytes) -> dict[str, Any]:
        topic = self.b2d_topic(uid)
        resp = await self._echo(topic, payload)
        return {"topic": topic, "payload_hex": payload.hex(" "), "echo_response": resp}
