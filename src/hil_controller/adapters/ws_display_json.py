"""Display Add / Write / Modify / Remove as protobuf JSON, for the generic sender.

These builders return ``(message_type, payload)``: a fully-qualified message
name and a camelCase JSON object. ``inject_protobuf`` hands both to the job's
protoMQ, which validates every field against the protos it actually imported
and wraps the message in its envelope (``ws.signal.BrokerToDevice`` for v2, the
``signals/broker/<sub>`` request for v1). No field numbers are hard-coded here,
so a broker built from the wrong ``protobuf_ref`` fails loudly with the field
name instead of sending bytes the firmware misreads.

Layouts (``proto`` / ``api`` stage parameters):

- ``alpha.6`` (**default**, ``api: v2``): Wippersnapper_Protobuf#247, merged to
  ``api-v2`` as ``7e536f8``. ``Add.descriptor`` is a ``Descriptor`` oneof
  ``spi=1`` (``SpiDescriptor{spi: ws.spi.Descriptor{pin_sck, pin_mosi?,
  pin_miso?, pin_cs?}, pin_dc, pin_sram_cs?, pin_busy?, pin_rst?}``) or
  ``i2c=2`` (``ws.i2c.Descriptor``). ``DisplayClass`` values are ``DC_*``.
  ``DisplayProperties.hide_status_bar`` is ``optional``: it is sent only when
  hiding the bar, so the bar is never hidden by accident.
  ``Write = {descriptor, content.message}``, ``Remove = {descriptor}``.
- ``alpha.5``: Protobuf#246 head ``0b22433``. As alpha.6 but
  ``Add.interface_type`` instead of ``Add.descriptor``, ``DISPLAY_CLASS_*``
  enum names, a plain ``bool status_bar`` (always sent) and an optional SPI
  ``bus`` number.
- ``v1``: the released WipperSnapper API (Wippersnapper_Protobuf ``master``,
  protoMQ's bundled ``protobufs-v1``). SPI TFT / EPD use
  ``wippersnapper.signal.v1.DisplayRequest`` (``signals/broker/display``),
  whose ``driver`` is an enum and whose Write / Remove go by ``name``. I2C
  OLED (SSD1306), character LCD and LED backpack are v1 *I2C output* devices:
  ``wippersnapper.signal.v1.I2CRequest`` (``signals/broker/i2c``) with
  ``req_i2c_device_init{is_output_device, i2c_output_add}`` /
  ``req_i2c_device_out_write`` / ``req_i2c_device_deinit`` and integer pins.
  The firmware picks the output driver by component name
  (:data:`V1_I2C_OUTPUT_NAMES`, e.g. ``chardisplay16x2``), so ``driver`` is
  mapped to one of those names, never sent as a chip string.

The i8080 hand-encoded builders (alpha.1 / alpha.2 / alpha.5) stay in
:mod:`ws_display_inject` (``kind: display_add_i8080``).

The firmware (``display/controller.cpp`` ``sameDisplayDescriptor``) finds an
SPI display by ``pin_cs`` and an I2C display by address + SCL/SDA + mux, so
Write / Remove / Modify reuse the Add's descriptor: give them the same ``spi`` /
``i2c`` block. ``pin_cs`` is optional on every action alike: two CS-less SPI
descriptors name the same display, so a display added without CS is written /
removed without CS. v2 ``pin_sck`` is required everywhere. Driver strings are
passed through untouched for v2 (``ST7789``, ``UC8151``, ``charlcd``,
``quadalphanum`` ...).

v1 SPI pins are parsed by the firmware (``display/hardware.cpp`` ``parsePin``)
as ``D<n>`` and anything else becomes -1, so the v1 builder requires that form
and the pins each panel type needs: TFT ``pin_cs``, ``pin_dc``, ``pin_mosi``,
``pin_sck`` (``pin_rst``, ``pin_miso`` optional); EPD ``pin_cs``, ``pin_dc``
(``pin_rst``, ``pin_sram_cs``, ``pin_busy`` optional).
"""

from __future__ import annotations

import re
from typing import Any, NoReturn

DISPLAY_LAYOUTS: tuple[str, ...] = ("alpha.6", "alpha.5", "v1")
DEFAULT_DISPLAY_LAYOUT = "alpha.6"
ACTIONS: tuple[str, ...] = ("add", "write", "modify", "remove")
CLASSES: tuple[str, ...] = ("tft", "epd", "oled", "char_lcd", "led_backpack")

#: The Wippersnapper_Protobuf ``VERSION`` each layout corresponds to; the stage
#: refuses to send when the job's broker imported a different one.
LAYOUT_VERSION = {"alpha.6": "2.0.0-alpha.6", "alpha.5": "2.0.0-alpha.5"}
#: Full Wippersnapper_Protobuf SHAs to pin ``params.protobuf_ref`` to per layout
#: (docs/api.md "protoMQ and protobuf refs"). v1 protos are protoMQ's own bundle.
LAYOUT_PROTOBUF_REF = {
    "alpha.6": "7e536f8dda59b940c2993d9f2e1ca38c68bb2dd8",  # #247 merge = api-v2
    "alpha.5": "0b22433bef7655042d49152670fbc0afad296e13",  # #246 head
}

_ALIASES = {
    "v2": "alpha.6",
    "2.0.0-alpha.6": "alpha.6",
    "pb247": "alpha.6",
    "2.0.0-alpha.5": "alpha.5",
    "pb246": "alpha.5",
    "1": "v1",
    "master": "v1",
}
_V2_CLASS = {
    "tft": "TFT", "epd": "EPD", "oled": "OLED", "char_lcd": "CHAR_LCD",
    "led_backpack": "LED_BACKPACK",
}
_SPI_CLASSES = ("tft", "epd")
_EPD_MODES = {
    "mono": "EPD_MODE_MONO",
    "grayscale4": "EPD_MODE_GRAYSCALE4",
    "tricolor": "EPD_MODE_TRICOLOR",
    "quadcolor": "EPD_MODE_QUADCOLOR",
}
_V1_DRIVERS = {
    "ST7789": "DISPLAY_DRIVER_TFT_ST7789",
    "SSD1680": "DISPLAY_DRIVER_EPD_SSD1680",
    "ILI0373": "DISPLAY_DRIVER_EPD_ILI0373",
}
#: v1 firmware (``WipperSnapper_I2C.cpp`` ``initI2CDevice``) picks an I2C output
#: driver by the component name in ``i2c_device_name``, not by chip, and answers
#: anything else with ``BUS_RESPONSE_UNSUPPORTED_SENSOR``. The OLED names all take
#: ``ssd1306_config``; the two ``fthrwingoled128x64*`` names drive an SH1107.
V1_I2C_OUTPUT_NAMES: dict[str, tuple[str, ...]] = {
    "char_lcd": ("chardisplay16x2", "chardisplay20x4"),
    "led_backpack": ("quadalphanum", "7seg"),
    "oled": (
        "oled128x64default", "oled128x64large", "oled128x32default", "oled128x32large",
        "oled64x32default", "oled64x32large", "oled32x64large",
        "fthrwingoled128x32", "fthrwingoled128x32lg",
        "fthrwingoled128x64", "fthrwingoled128x64lg",
    ),
}
#: v1 ``TftSpiConfig`` / ``EpdSpiConfig`` pins: (required, optional). The
#: firmware parses each with ``parsePin`` (``D<n>``, else -1).
_V1_SPI_PINS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "tft": (("pin_cs", "pin_dc", "pin_mosi", "pin_sck"), ("pin_rst", "pin_miso")),
    "epd": (("pin_cs", "pin_dc"), ("pin_rst", "pin_sram_cs", "pin_busy")),
}
_V1_PIN_RE = re.compile(r"D\d+")
_SPI_KEYS = ("pin_sck", "pin_mosi", "pin_miso", "pin_cs", "pin_dc", "pin_rst",
             "pin_sram_cs", "pin_busy", "bus")
_I2C_KEYS = ("pin_scl", "pin_sda", "address", "mux_address", "mux_channel",
             "port", "frequency")
_COMMON = ("display_class", "name", "driver", "panel", "spi", "i2c")
_GEOMETRY = ("width", "height", "rotation", "text_size", "status_bar", "hide_status_bar")
_ALLOWED = {
    "add": (*_COMMON, *_GEOMETRY, "mode", "rows", "columns", "brightness", "alignment",
            "message"),
    "write": (*_COMMON, "message", "enable_backlight"),
    "remove": _COMMON,
}
_ALLOWED["modify"] = (*_ALLOWED["add"], "previous")


class DisplayParamError(ValueError):
    """A display builder parameter is missing, unknown or out of range."""


def resolve_display_layout(proto: str | None = None, api: str | None = None) -> str:
    """``proto`` (layout) wins over ``api`` (``v1`` / ``v2``); default alpha.6."""
    raw = proto if proto not in (None, "") else api
    if raw is None or str(raw).strip() == "":
        return DEFAULT_DISPLAY_LAYOUT
    key = str(raw).strip().lower()
    key = _ALIASES.get(key, key)
    if key in ("alpha.1", "alpha.2"):
        raise DisplayParamError(
            f"display proto {key}: the SPI/I2C display builders cover "
            f"{', '.join(DISPLAY_LAYOUTS)}; send alpha.1/alpha.2 SPI or I2C displays with "
            "message_type + payload_json (i8080 keeps kind=display_add_i8080)"
        )
    if key not in DISPLAY_LAYOUTS:
        raise DisplayParamError(
            f"unknown display proto/api {raw!r}; expected one of "
            f"{', '.join(DISPLAY_LAYOUTS)} or api v1 / v2 (default {DEFAULT_DISPLAY_LAYOUT})"
        )
    return key


# --------------------------------------------------------------------------- #
# parameter helpers                                                           #
# --------------------------------------------------------------------------- #
def _fail(action: str, key: str, why: str) -> DisplayParamError:
    return DisplayParamError(f"display_{action}: params.{key}: {why}")


def _str(action: str, params: dict[str, Any], key: str, *, required: bool = False) -> str | None:
    value = params.get(key)
    if value is None or value == "":
        if required:
            raise _fail(action, key, "required")
        return None
    if not isinstance(value, str):
        raise _fail(action, key, f"string required, got {value!r}")
    return value


def _int(
    action: str,
    params: dict[str, Any],
    key: str,
    *,
    default: int | None = None,
    required: bool = False,
    lo: int | None = None,
    hi: int | None = None,
) -> int | None:
    value = params.get(key, default)
    if value is None:
        if required:
            raise _fail(action, key, "required")
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _fail(action, key, f"integer required, got {value!r}")
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise _fail(action, key, f"{value} out of range {lo}..{hi}")
    return value


def _bool(action: str, params: dict[str, Any], key: str, default: bool | None) -> bool | None:
    value = params.get(key, default)
    if value is not None and not isinstance(value, bool):
        raise _fail(action, key, f"boolean required, got {value!r}")
    return value


def _check_keys(action: str, params: dict[str, Any]) -> None:
    allowed = _ALLOWED[action]
    for key in params:
        if key not in allowed:
            raise _fail(action, key, f"unknown parameter (allowed: {', '.join(allowed)})")
    _check_bus_keys(action, params)
    previous = params.get("previous")
    if isinstance(previous, dict):  # modify: the old bus block(s), same key rules
        _check_bus_keys(action, previous, prefix="previous.")


def _check_bus_keys(action: str, params: dict[str, Any], *, prefix: str = "") -> None:
    for block, keys in (("spi", _SPI_KEYS), ("i2c", _I2C_KEYS)):
        sub = params.get(block)
        if sub is None:
            continue
        if not isinstance(sub, dict):
            raise _fail(action, prefix + block, "object required")
        for key in sub:
            if key not in keys:
                raise _fail(
                    action, f"{prefix}{block}.{key}",
                    f"unknown parameter (allowed: {', '.join(keys)})",
                )


def _display_class(action: str, params: dict[str, Any]) -> str:
    value = params.get("display_class")
    if value is None:
        raise _fail(action, "display_class", f"required, one of {', '.join(CLASSES)}")
    key = str(value).strip().lower()
    if key not in CLASSES:
        raise _fail(action, "display_class", f"{value!r} is not one of {', '.join(CLASSES)}")
    return key


def _bus(action: str, params: dict[str, Any]) -> str:
    has_spi, has_i2c = "spi" in params, "i2c" in params
    if has_spi == has_i2c:
        raise _fail(
            action, "spi / params.i2c",
            "give exactly one bus block: spi {pin_sck, ...} or i2c {pin_scl, pin_sda, address}",
        )
    return "spi" if has_spi else "i2c"


def _camel(key: str) -> str:
    head, *rest = key.split("_")
    return head + "".join(part.title() for part in rest)


def _v1_pin(action: str, key: str, value: Any) -> int:
    """v1 I2C pins are integers; accept ``33`` or a name like ``"D33"`` / ``"GPIO33"``
    (digits after a non-numeric prefix, the same rule as the v2 firmware)."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        m = re.fullmatch(r"[A-Za-z_]*(\d+)", value.strip())
        if m:
            return int(m.group(1))
    raise _fail(action, key, f"v1 needs an integer pin (or a name like 'D33'), got {value!r}")


# --------------------------------------------------------------------------- #
# v2 (alpha.5 / alpha.6)                                                      #
# --------------------------------------------------------------------------- #
def _v2_descriptor(action: str, params: dict[str, Any], layout: str) -> dict[str, Any]:
    bus = _bus(action, params)
    if bus == "spi":
        spi = params["spi"]
        base: dict[str, Any] = {"pinSck": _str(action, spi, "pin_sck", required=True)}
        if layout == "alpha.5":
            bus_no = _int(action, spi, "bus", lo=0)
            if bus_no:
                base = {"bus": bus_no, **base}
        elif "bus" in spi:
            raise _fail(action, "spi.bus", "not in alpha.6 (ws.spi.Descriptor has no bus)")
        for key, name in (("pin_mosi", "pinMosi"), ("pin_miso", "pinMiso"), ("pin_cs", "pinCs")):
            value = _str(action, spi, key)
            if value is not None:
                base[name] = value
        desc: dict[str, Any] = {"spi": base}
        for key, name in (
            ("pin_dc", "pinDc"), ("pin_rst", "pinRst"),
            ("pin_sram_cs", "pinSramCs"), ("pin_busy", "pinBusy"),
        ):
            value = _str(action, spi, key)
            if value is not None:
                desc[name] = value
        return {"spi": desc}
    i2c = params["i2c"]
    space: dict[str, Any] = {
        "pinScl": _str(action, i2c, "pin_scl", required=True),
        "pinSda": _str(action, i2c, "pin_sda", required=True),
    }
    mux = _int(action, i2c, "mux_address", lo=0, hi=0x7F)
    if not mux and i2c.get("mux_channel") is not None:
        raise _fail(action, "i2c.mux_channel", "needs i2c.mux_address (the mux to switch)")
    if mux:
        space["muxAddress"] = mux
        space["muxChannel"] = _int(action, i2c, "mux_channel", default=0, lo=0, hi=7)
    for key in ("port", "frequency"):
        if key in i2c:
            raise _fail(action, f"i2c.{key}", "v1 only (v2 picks the bus from its pins)")
    return {"i2c": {"addressSpace": space,
                    "address": _int(action, i2c, "address", required=True, lo=1, hi=0x7F)}}


def _v2_properties(action: str, params: dict[str, Any], layout: str) -> dict[str, Any]:
    props: dict[str, Any] = {
        "width": _int(action, params, "width", required=True, lo=1),
        "height": _int(action, params, "height", required=True, lo=1),
        "rotation": _int(action, params, "rotation", default=0, lo=0, hi=3),
        "textSize": _int(action, params, "text_size", default=1, lo=0),
    }
    show = _bool(action, params, "status_bar", None)
    hide = _bool(action, params, "hide_status_bar", None)
    if show is not None and hide is not None and show == hide:
        raise _fail(action, "status_bar", "contradicts params.hide_status_bar")
    shown = True if show is None and hide is None else (show if show is not None else not hide)
    if layout == "alpha.6":
        if not shown:
            props["hideStatusBar"] = True  # optional field: absent = bar shown
    else:
        props["statusBar"] = shown  # alpha.5 plain bool: absent = false = hidden
    return props


def _v2_add(action: str, params: dict[str, Any], layout: str) -> dict[str, Any]:
    cls = _display_class(action, params)
    descriptor = _v2_descriptor(action, params, layout)
    if cls in _SPI_CLASSES and "spi" not in descriptor:
        raise _fail(action, "spi", f"{cls} displays are SPI in the v2 builders")
    prefix = "DC_" if layout == "alpha.6" else "DISPLAY_CLASS_"
    add: dict[str, Any] = {
        "name": _str(action, params, "name", required=True),
        "type": prefix + _V2_CLASS[cls],
        "driver": _str(action, params, "driver", required=True),
    }
    panel = _str(action, params, "panel")
    if panel is not None:
        add["panel"] = panel
    add["descriptor" if layout == "alpha.6" else "interfaceType"] = descriptor
    if cls in ("tft", "oled"):
        add["configDisplay"] = _v2_properties(action, params, layout)
    elif cls == "epd":
        mode = str(params.get("mode", "mono")).lower()
        modes = dict(_EPD_MODES)
        if layout == "alpha.5":
            modes.pop("tricolor")
            modes.pop("quadcolor")
        if mode not in modes:
            raise _fail(action, "mode", f"{mode!r} is not one of {', '.join(modes)}")
        add["configEpd"] = {
            "mode": modes[mode], "properties": _v2_properties(action, params, layout),
        }
    elif cls == "char_lcd":
        add["configCharLcd"] = {
            "rows": _int(action, params, "rows", default=2, lo=1),
            "columns": _int(action, params, "columns", default=16, lo=1),
        }
    else:  # led_backpack
        alignment = str(params.get("alignment", "left")).lower()
        if alignment not in ("left", "right"):
            raise _fail(action, "alignment", f"{alignment!r} is not left / right")
        add["configLed"] = {
            "brightness": _int(action, params, "brightness", default=15, lo=0, hi=15),
            "alignment": "LBA_" + alignment.upper(),
        }
    message = _str(action, params, "message")
    if message is not None:
        # Initial write: the firmware writes it once the panel is up.
        add["write"] = {"descriptor": descriptor, "message": message}
    return add


def _v2(action: str, params: dict[str, Any], layout: str) -> dict[str, Any]:
    if action == "add":
        return {"add": _v2_add(action, params, layout)}
    if action == "write":
        if "enable_backlight" in params:
            raise _fail(action, "enable_backlight", "v1 character LCD only")
        return {"write": {
            "descriptor": _v2_descriptor(action, params, layout),
            "message": _str(action, params, "message", required=True),
        }}
    if action == "remove":
        return {"remove": {"descriptor": _v2_descriptor(action, params, layout)}}
    # modify: Remove (old descriptor, default = the new one) + Add.
    previous = params.get("previous") or {}
    if not isinstance(previous, dict) or set(previous) - {"spi", "i2c"}:
        raise _fail(action, "previous", "object with the old spi or i2c block")
    add_params = {k: v for k, v in params.items() if k != "previous"}
    old = dict(add_params)
    if previous:
        old = {k: v for k, v in old.items() if k not in ("spi", "i2c")}
        old.update(previous)
    return {"modify": {
        "remove": {"descriptor": _v2_descriptor(action, old, layout)},
        "add": _v2_add(action, add_params, layout),
    }}


# --------------------------------------------------------------------------- #
# v1                                                                          #
# --------------------------------------------------------------------------- #
def _v1_spi(action: str, params: dict[str, Any], cls: str) -> tuple[str, dict[str, Any]]:
    name = _str(action, params, "name", required=True)
    if action == "write":
        return "wippersnapper.signal.v1.DisplayRequest", {
            "displayWrite": {"name": name, "message": _str(action, params, "message",
                                                           required=True)},
        }
    if action == "remove":
        return "wippersnapper.signal.v1.DisplayRequest", {"displayRemove": {"name": name}}
    if _bus(action, params) != "spi":
        raise _fail(action, "spi", f"v1 {cls} displays are SPI (DisplayRequest)")
    for key in ("status_bar", "hide_status_bar", "panel"):
        if key in params:
            raise _fail(action, key, "not in the v1 display API")
    spi = params["spi"]
    driver = _str(action, params, "driver", required=True) or ""
    enum = _V1_DRIVERS.get(driver.upper(), driver if driver in _V1_DRIVERS.values() else None)
    if enum is None:
        raise _fail(
            action, "driver",
            f"v1 DisplayDriver is an enum: {driver!r} is not one of "
            f"{', '.join(_V1_DRIVERS)} (or {', '.join(_V1_DRIVERS.values())})",
        )
    pins: dict[str, Any] = {"bus": _int(action, spi, "bus", default=0, lo=0)}
    # Pins the v1 config has no field for (e.g. an EPD's pin_sck) are not sent,
    # so one spi block can serve both api v1 and v2.
    required, optional = _V1_SPI_PINS[cls]
    for key in required + optional:
        value = _str(action, spi, key, required=key in required)
        if value is None:
            continue
        if not _V1_PIN_RE.fullmatch(value):
            raise _fail(action, f"spi.{key}", f"v1 firmware parses pins as 'D<n>' (e.g. 'D9'), "
                        f"got {value!r}")
        pins[_camel(key)] = value
    add: dict[str, Any] = {
        "type": f"DISPLAY_TYPE_{_V2_CLASS[cls]}", "driver": enum, "name": name,
    }
    width = _int(action, params, "width", required=True, lo=1)
    height = _int(action, params, "height", required=True, lo=1)
    text_size = _int(action, params, "text_size", default=1, lo=0)
    if cls == "tft":
        add["spiTft"] = pins
        add["configTft"] = {
            "width": width, "height": height,
            "rotation": _int(action, params, "rotation", default=0, lo=0, hi=3),
            "textSize": text_size,
        }
    else:
        mode = str(params.get("mode", "mono")).lower()
        if mode not in ("mono", "grayscale4"):
            raise _fail(action, "mode", f"v1 EPD mode {mode!r} is not mono / grayscale4")
        add["spiEpd"] = pins
        add["configEpd"] = {"mode": _EPD_MODES[mode], "width": width, "height": height,
                            "textSize": text_size}
    return "wippersnapper.signal.v1.DisplayRequest", {"displayAdd": add}


def _v1_i2c_name(action: str, params: dict[str, Any], cls: str) -> str | None:
    """The v1 component name for ``i2c_device_name``.

    Accepts a v1 name (:data:`V1_I2C_OUTPUT_NAMES`) or maps the v2 driver
    strings: ``charlcd`` -> ``chardisplay<columns>x<rows>``, ``SSD1306`` ->
    ``oled<width>x<height>default``, ``SH1107`` -> ``fthrwingoled128x64``.
    A write is matched by address only, so there the name is optional and
    left out when it can't be mapped without the Add's geometry.
    """
    names = V1_I2C_OUTPUT_NAMES[cls]
    driver = _str(action, params, "driver", required=action == "add")
    if driver is None:
        return None
    low = driver.lower()
    if low in names:
        return low
    mapped: str | None = None
    if cls == "char_lcd" and low == "charlcd":
        rows = _int(action, params, "rows", default=2, lo=1)
        columns = _int(action, params, "columns", default=16, lo=1)
        mapped = f"chardisplay{columns}x{rows}"
    elif cls == "oled" and low == "ssd1306":
        if "width" not in params or "height" not in params:
            if action != "add":
                return None
            _v1_name_error(action, driver, names)
        mapped = f"oled{params['width']}x{params['height']}default"
    elif cls == "oled" and low == "sh1107":
        mapped = "fthrwingoled128x64"
    if mapped in names:
        return mapped
    _v1_name_error(action, driver, names, mapped)


def _v1_name_error(
    action: str, driver: str, names: tuple[str, ...], mapped: str | None = None
) -> NoReturn:
    why = f" (maps to {mapped!r}, which v1 does not have)" if mapped else ""
    raise _fail(
        action, "driver",
        f"v1 I2C output devices are picked by component name: {driver!r}{why} is not "
        f"one of {', '.join(names)}",
    )


def _v1_i2c(action: str, params: dict[str, Any], cls: str) -> tuple[str, dict[str, Any]]:
    if _bus(action, params) != "i2c":
        raise _fail(action, "i2c", f"v1 {cls} displays are I2C output devices")
    i2c = params["i2c"]
    if i2c.get("mux_address"):
        raise _fail(action, "i2c.mux_address", "v1 I2C output devices have no mux addressing")
    address = _int(action, i2c, "address", required=True, lo=1, hi=0x7F)
    port = _int(action, i2c, "port", default=0, lo=0)
    req = "wippersnapper.signal.v1.I2CRequest"
    if action == "remove":
        return req, {"reqI2cDeviceDeinit": {"i2cPortNumber": port, "i2cDeviceAddress": address}}
    driver = _v1_i2c_name(action, params, cls)
    if action == "write":
        message = _str(action, params, "message", required=True)
        if cls == "char_lcd":
            write: dict[str, Any] = {"writeCharLcd": {"message": message}}
            backlight = _bool(action, params, "enable_backlight", None)
            if backlight is not None:
                write["writeCharLcd"]["enableBacklight"] = backlight
        elif cls == "led_backpack":
            write = {"writeLedBackpack": {"message": message}}
        else:
            write = {"writeSsd1306": {"message": message}}
        out_write: dict[str, Any] = {"i2cDeviceAddress": address, **write}
        if driver:
            out_write["i2cDeviceName"] = driver
        return req, {"reqI2cDeviceOutWrite": out_write}
    if cls == "char_lcd":
        config: dict[str, Any] = {"charLcdConfig": {
            "rows": _int(action, params, "rows", default=2, lo=1),
            "columns": _int(action, params, "columns", default=16, lo=1),
        }}
    elif cls == "led_backpack":
        alignment = str(params.get("alignment", "left")).lower()
        if alignment not in ("left", "right"):
            raise _fail(action, "alignment", f"{alignment!r} is not left / right")
        config = {"ledBackpackConfig": {
            "brightness": _int(action, params, "brightness", default=15, lo=0, hi=15),
            "alignment": f"LED_BACKPACK_ALIGNMENT_{alignment.upper()}",
        }}
    else:
        text_size = _int(action, params, "text_size", default=1, lo=1, hi=2)
        config = {"ssd1306Config": {
            "width": _int(action, params, "width", required=True, lo=1),
            "height": _int(action, params, "height", required=True, lo=1),
            "textSize": f"SSD1306_TEXT_SIZE_{text_size}",
        }}
    init: dict[str, Any] = {
        "i2cPortNumber": port,
        "i2cDeviceAddress": address,
        "i2cDeviceName": driver,
        "isOutputDevice": True,
        "i2cOutputAdd": config,
    }
    if "pin_scl" in i2c or "pin_sda" in i2c:
        init["i2cBusInitReq"] = {
            "i2cPinScl": _v1_pin(action, "i2c.pin_scl", i2c.get("pin_scl")),
            "i2cPinSda": _v1_pin(action, "i2c.pin_sda", i2c.get("pin_sda")),
            "i2cFrequency": _int(action, i2c, "frequency", default=100000, lo=1),
            "i2cPortNumber": port,
        }
    return req, {"reqI2cDeviceInit": init}


def _v1(action: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if action == "modify":
        raise _fail(action, "proto", "v1 has no display Modify; send remove then add")
    cls = _display_class(action, params)
    if cls in _SPI_CLASSES:
        return _v1_spi(action, params, cls)
    return _v1_i2c(action, params, cls)


# --------------------------------------------------------------------------- #
# entry point                                                                 #
# --------------------------------------------------------------------------- #
def build_display_message(
    action: str,
    params: dict[str, Any],
    *,
    proto: str | None = None,
    api: str | None = None,
) -> tuple[str, dict[str, Any], str]:
    """Build a display message: returns ``(message_type, payload, layout)``.

    *action* is ``add`` / ``write`` / ``modify`` / ``remove``. *params* use
    snake_case (see the module docstring and ``docs/api.md``). Raises
    :class:`DisplayParamError` naming the offending parameter.
    """
    if action not in ACTIONS:
        raise DisplayParamError(f"unknown display action {action!r}; one of {', '.join(ACTIONS)}")
    if not isinstance(params, dict):
        raise DisplayParamError(f"display_{action}: params must be an object")
    # params may carry the selector too (as stage params do); kwargs win.
    layout = resolve_display_layout(proto or params.get("proto"), api or params.get("api"))
    params = {k: v for k, v in params.items() if k not in ("proto", "api")}
    _check_keys(action, params)
    if layout == "v1":
        message_type, payload = _v1(action, params)
        return message_type, payload, layout
    return "ws.display.B2D", _v2(action, params, layout), layout
