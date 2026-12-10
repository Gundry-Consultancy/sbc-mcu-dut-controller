"""Display Add / Write / Modify / Remove JSON builders against the real protos.

Each builder payload is parsed with python-protobuf into the message type the
job's protoMQ would encode, using descriptor sets compiled from the pinned
proto sources (tests/fixtures/protos, MANIFEST.json): Wippersnapper_Protobuf
7e536f8 (alpha.6, #247), 0b22433 (alpha.5, #246) and protoMQ's V1 bundle.
``ParseDict`` rejects unknown field / enum names, so a builder that drifts from
the protos fails here, and the wire round trip proves presence semantics
(``hide_status_bar``) and the oneof arms.
"""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("google.protobuf")

from google.protobuf import descriptor_pb2, descriptor_pool, json_format, message_factory

from hil_controller.adapters.ws_display_json import (
    DEFAULT_DISPLAY_LAYOUT,
    LAYOUT_PROTOBUF_REF,
    V1_I2C_OUTPUT_NAMES,
    DisplayParamError,
    build_display_message,
    resolve_display_layout,
)

FIXTURES = Path(__file__).parent / "fixtures" / "protos"
DESC = {
    "alpha.6": "api-v2-alpha.6-7e536f8.desc",
    "alpha.5": "api-v2-alpha.5-0b22433.desc",
    "v1": "v1-protomq-9e2e1bf.desc",
}

TFT = {
    "display_class": "tft", "name": "tft0", "driver": "ST7789",
    "spi": {"pin_sck": "D36", "pin_mosi": "D35", "pin_cs": "D42", "pin_dc": "D40",
            "pin_rst": "D41"},
    "width": 240, "height": 135, "rotation": 1, "text_size": 2,
}
EPD = {
    "display_class": "epd", "name": "epd0", "driver": "UC8151", "panel": "adafruit-4086",
    "spi": {"pin_sck": "SCK", "pin_mosi": "MOSI", "pin_cs": "D9", "pin_dc": "D10",
            "pin_sram_cs": "D6", "pin_busy": "D7"},
    "width": 296, "height": 128, "mode": "mono",
}
OLED = {
    "display_class": "oled", "name": "oled0", "driver": "SSD1306",
    "i2c": {"pin_scl": "SCL", "pin_sda": "SDA", "address": 0x3C},
    "width": 128, "height": 64,
}
LCD = {
    "display_class": "char_lcd", "name": "lcd0", "driver": "charlcd",
    "i2c": {"pin_scl": "D34", "pin_sda": "D33", "address": 0x20}, "rows": 2, "columns": 16,
}
LED = {
    "display_class": "led_backpack", "name": "seg0", "driver": "quadalphanum",
    "i2c": {"pin_scl": "D4", "pin_sda": "D3", "address": 0x70,
            "mux_address": 0x70, "mux_channel": 3},
    "brightness": 8, "alignment": "right",
}


@cache
def _pool(layout: str) -> descriptor_pool.DescriptorPool:
    fds = descriptor_pb2.FileDescriptorSet.FromString((FIXTURES / DESC[layout]).read_bytes())
    pool = descriptor_pool.DescriptorPool()
    for fd in fds.file:
        pool.Add(fd)
    return pool


def _cls(layout: str, name: str) -> Any:
    return message_factory.GetMessageClass(_pool(layout).FindMessageTypeByName(name))


def _roundtrip(layout: str, message_type: str, payload: dict[str, Any]) -> Any:
    """ParseDict (strict names) -> wire -> parse: the decoded message."""
    cls = _cls(layout, message_type)
    msg = json_format.ParseDict(payload, cls())
    back = cls.FromString(msg.SerializeToString())
    assert back == msg
    return back


# --------------------------------------------------------------------------- #
# layout selection                                                            #
# --------------------------------------------------------------------------- #
def test_default_is_v2_alpha6_and_pins_7e536f8() -> None:
    assert DEFAULT_DISPLAY_LAYOUT == "alpha.6"
    assert resolve_display_layout() == "alpha.6"
    assert resolve_display_layout(api="v2") == "alpha.6"
    assert resolve_display_layout(api="v1") == "v1"
    assert resolve_display_layout(proto="alpha.5", api="v1") == "alpha.5"  # proto wins
    assert LAYOUT_PROTOBUF_REF["alpha.6"].startswith("7e536f8")


@pytest.mark.parametrize("bad", ["alpha.1", "alpha.2"])
def test_pre_235_layouts_point_at_generic_send(bad: str) -> None:
    with pytest.raises(DisplayParamError, match="message_type \\+ payload_json"):
        build_display_message("add", TFT, proto=bad)


def test_unknown_layout() -> None:
    with pytest.raises(DisplayParamError, match="unknown display proto/api"):
        build_display_message("add", TFT, proto="alpha.9")


# --------------------------------------------------------------------------- #
# v2 alpha.6 (#247)                                                           #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("params", [TFT, EPD, OLED, LCD, LED], ids=lambda p: p["display_class"])
def test_alpha6_add_roundtrips_through_real_protos(params: dict[str, Any]) -> None:
    mtype, payload, layout = build_display_message("add", params)
    assert (mtype, layout) == ("ws.display.B2D", "alpha.6")
    msg = _roundtrip("alpha.6", mtype, payload)
    add = msg.add
    assert add.name == params["name"]
    assert add.driver == params["driver"]  # passed through untouched
    arm = add.descriptor.WhichOneof("descriptor")
    assert arm == ("spi" if "spi" in params else "i2c")
    expected_config = {
        "tft": "config_display", "oled": "config_display", "epd": "config_epd",
        "char_lcd": "config_char_lcd", "led_backpack": "config_led",
    }[params["display_class"]]
    assert add.WhichOneof("config") == expected_config


def test_alpha6_spi_descriptor_fields() -> None:
    _, payload, _ = build_display_message("add", TFT)
    spi = _roundtrip("alpha.6", "ws.display.B2D", payload).add.descriptor.spi
    assert spi.spi.pin_sck == "D36" and spi.spi.pin_cs == "D42"
    assert spi.pin_dc == "D40" and spi.pin_rst == "D41"
    assert not spi.spi.HasField("pin_miso")  # optional pins absent when not given
    assert not spi.HasField("pin_busy")


def test_alpha6_class_enum_and_char_lcd_config() -> None:
    _, payload, _ = build_display_message("add", LCD)
    add = _roundtrip("alpha.6", "ws.display.B2D", payload).add
    enum = _pool("alpha.6").FindEnumTypeByName("ws.display.DisplayClass")
    assert enum.values_by_number[add.type].name == "DC_CHAR_LCD"
    assert (add.config_char_lcd.rows, add.config_char_lcd.columns) == (2, 16)
    i2c = add.descriptor.i2c
    assert (i2c.address, i2c.address_space.pin_scl, i2c.address_space.pin_sda) == (
        0x20, "D34", "D33",
    )


@pytest.mark.parametrize(
    ("given", "present"),
    [({}, False), ({"status_bar": True}, False), ({"status_bar": False}, True),
     ({"hide_status_bar": True}, True), ({"hide_status_bar": False}, False)],
)
def test_alpha6_hide_status_bar_sent_only_when_hiding(given: dict, present: bool) -> None:
    _, payload, _ = build_display_message("add", {**TFT, **given})
    props = _roundtrip("alpha.6", "ws.display.B2D", payload).add.config_display
    assert props.HasField("hide_status_bar") is present
    if present:
        assert props.hide_status_bar is True


def test_alpha6_epd_properties_carry_status_bar() -> None:
    _, payload, _ = build_display_message("add", {**EPD, "status_bar": False})
    cfg = _roundtrip("alpha.6", "ws.display.B2D", payload).add.config_epd
    assert cfg.properties.HasField("hide_status_bar")
    assert (cfg.properties.width, cfg.properties.height) == (296, 128)


def test_status_bar_contradiction_is_an_error() -> None:
    with pytest.raises(DisplayParamError, match="params.status_bar"):
        build_display_message("add", {**TFT, "status_bar": True, "hide_status_bar": True})


@pytest.mark.parametrize("params", [TFT, OLED], ids=["spi", "i2c"])
def test_write_and_remove_reuse_the_add_descriptor(params: dict[str, Any]) -> None:
    _, add, _ = build_display_message("add", params)
    bus = {k: params[k] for k in ("spi", "i2c") if k in params}
    _, write, _ = build_display_message("write", {**bus, "message": "Hello\nHIL"})
    _, remove, _ = build_display_message("remove", bus)
    assert write["write"]["descriptor"] == add["add"]["descriptor"]
    assert remove["remove"]["descriptor"] == add["add"]["descriptor"]
    w = _roundtrip("alpha.6", "ws.display.B2D", write).write
    assert w.message == "Hello\nHIL" and w.WhichOneof("content") == "message"
    _roundtrip("alpha.6", "ws.display.B2D", remove)


def test_add_with_initial_message_writes_on_add() -> None:
    _, payload, _ = build_display_message("add", {**TFT, "message": "boot"})
    add = _roundtrip("alpha.6", "ws.display.B2D", payload).add
    assert add.write.message == "boot"
    assert add.write.descriptor == add.descriptor


def test_modify_removes_old_descriptor_and_adds_new() -> None:
    old = {"spi": {**TFT["spi"], "pin_cs": "D5"}}
    _, payload, _ = build_display_message("modify", {**TFT, "rotation": 3, "previous": old})
    mod = _roundtrip("alpha.6", "ws.display.B2D", payload).modify
    assert mod.remove.descriptor.spi.spi.pin_cs == "D5"
    assert mod.add.descriptor.spi.spi.pin_cs == "D42"
    assert mod.add.config_display.rotation == 3
    _, same, _ = build_display_message("modify", TFT)
    assert same["modify"]["remove"]["descriptor"] == same["modify"]["add"]["descriptor"]


def test_b2d_rides_broker_to_device_field_36() -> None:
    _, payload, _ = build_display_message("write", {"spi": TFT["spi"], "message": "x"})
    envelope = _cls("alpha.6", "ws.signal.BrokerToDevice")
    msg = json_format.ParseDict({"display": payload}, envelope())
    assert envelope.DESCRIPTOR.fields_by_name["display"].number == 36
    assert msg.SerializeToString()[:2] == bytes([0xA2, 0x02])  # tag (36 << 3) | 2


# --------------------------------------------------------------------------- #
# v2 alpha.5 (#246)                                                           #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("params", [TFT, EPD, OLED, LCD, LED], ids=lambda p: p["display_class"])
def test_alpha5_add_roundtrips(params: dict[str, Any]) -> None:
    mtype, payload, layout = build_display_message("add", params, proto="alpha.5")
    assert layout == "alpha.5"
    add = _roundtrip("alpha.5", mtype, payload).add
    assert add.interface_type.WhichOneof("descriptor") == ("spi" if "spi" in params else "i2c")


def test_alpha5_status_bar_is_a_plain_bool() -> None:
    _, shown, _ = build_display_message("add", TFT, proto="alpha.5")
    assert shown["add"]["configDisplay"]["statusBar"] is True
    assert _roundtrip("alpha.5", "ws.display.B2D", shown).add.config_display.status_bar is True
    _, hidden, _ = build_display_message("add", {**TFT, "status_bar": False}, proto="alpha.5")
    assert hidden["add"]["configDisplay"]["statusBar"] is False


def test_layouts_are_not_interchangeable() -> None:
    """An alpha.6 payload fails against alpha.5 protos by name (and vice versa),
    which is why the broker's protobuf_ref must match the firmware."""
    _, six, _ = build_display_message("add", TFT)
    with pytest.raises(json_format.ParseError, match="descriptor|DC_TFT"):
        json_format.ParseDict(six, _cls("alpha.5", "ws.display.B2D")())
    _, five, _ = build_display_message("add", TFT, proto="alpha.5")
    with pytest.raises(json_format.ParseError, match="interfaceType|DISPLAY_CLASS_TFT"):
        json_format.ParseDict(five, _cls("alpha.6", "ws.display.B2D")())


def test_spi_bus_only_in_alpha5() -> None:
    spi = {**TFT["spi"], "bus": 1}
    _, payload, _ = build_display_message("add", {**TFT, "spi": spi}, proto="alpha.5")
    assert _roundtrip("alpha.5", "ws.display.B2D", payload).add.interface_type.spi.spi.bus == 1
    with pytest.raises(DisplayParamError, match="params.spi.bus"):
        build_display_message("add", {**TFT, "spi": spi})


# --------------------------------------------------------------------------- #
# v1                                                                          #
# --------------------------------------------------------------------------- #
def test_v1_tft_add_write_remove_display_request() -> None:
    mtype, add, layout = build_display_message("add", TFT, api="v1")
    assert (mtype, layout) == ("wippersnapper.signal.v1.DisplayRequest", "v1")
    msg = _roundtrip("v1", mtype, add).display_add
    assert msg.name == "tft0" and msg.spi_tft.pin_sck == "D36" and msg.config_tft.rotation == 1
    driver_enum = _pool("v1").FindEnumTypeByName("wippersnapper.display.v1.DisplayDriver")
    assert driver_enum.values_by_number[msg.driver].name == "DISPLAY_DRIVER_TFT_ST7789"
    _, write, _ = build_display_message(
        "write", {"display_class": "tft", "name": "tft0", "message": "hi"}, api="v1"
    )
    assert _roundtrip("v1", mtype, write).display_write.name == "tft0"
    _, remove, _ = build_display_message(
        "remove", {"display_class": "tft", "name": "tft0"}, api="v1"
    )
    assert _roundtrip("v1", mtype, remove).display_remove.name == "tft0"


def test_v1_epd_add() -> None:
    params = {**EPD, "driver": "SSD1680"}
    params.pop("panel")
    mtype, add, _ = build_display_message("add", params, api="v1")
    msg = _roundtrip("v1", mtype, add).display_add
    assert msg.spi_epd.pin_busy == "D7" and msg.config_epd.width == 296


def test_v1_driver_is_an_enum() -> None:
    with pytest.raises(DisplayParamError, match="params.driver: v1 DisplayDriver is an enum"):
        build_display_message("add", {**TFT, "driver": "ILI9341"}, api="v1")


@pytest.mark.parametrize(
    ("params", "arm"),
    [(LCD, "char_lcd_config"), ({**LED, "i2c": {"address": 0x70}}, "led_backpack_config"),
     ({**OLED, "i2c": {"address": 0x3C}}, "ssd1306_config")],
)
def test_v1_i2c_output_devices(params: dict[str, Any], arm: str) -> None:
    mtype, add, _ = build_display_message("add", params, api="v1")
    assert mtype == "wippersnapper.signal.v1.I2CRequest"
    init = _roundtrip("v1", mtype, add).req_i2c_device_init
    assert init.is_output_device is True
    assert init.i2c_output_add.WhichOneof("config") == arm
    # v1 firmware picks the driver by component name, never by chip string.
    assert init.i2c_device_name in V1_I2C_OUTPUT_NAMES[params["display_class"]]


@pytest.mark.parametrize(
    ("params", "name"),
    [
        (LCD, "chardisplay16x2"),
        ({**LCD, "rows": 4, "columns": 20}, "chardisplay20x4"),
        ({**LCD, "driver": "chardisplay20x4"}, "chardisplay20x4"),
        ({**OLED, "i2c": {"address": 0x3C}}, "oled128x64default"),
        ({**OLED, "i2c": {"address": 0x3C}, "height": 32}, "oled128x32default"),
        ({**OLED, "i2c": {"address": 0x3C}, "driver": "SH1107"}, "fthrwingoled128x64"),
        ({**OLED, "i2c": {"address": 0x3C}, "driver": "oled128x64large"}, "oled128x64large"),
        ({**LED, "i2c": {"address": 0x70}}, "quadalphanum"),
        ({**LED, "i2c": {"address": 0x70}, "driver": "7seg"}, "7seg"),
    ],
)
def test_v1_i2c_component_names(params: dict[str, Any], name: str) -> None:
    _, add, _ = build_display_message("add", params, api="v1")
    assert add["reqI2cDeviceInit"]["i2cDeviceName"] == name


@pytest.mark.parametrize(
    "params",
    [
        {**LCD, "rows": 4, "columns": 16},  # no chardisplay16x4 in v1
        {**OLED, "i2c": {"address": 0x3C}, "width": 96, "height": 16},
        {**OLED, "i2c": {"address": 0x3C}, "driver": "SSD1309"},
        {**LED, "i2c": {"address": 0x70}, "driver": "HT16K33"},
    ],
)
def test_v1_i2c_unknown_component_name_is_refused(params: dict[str, Any]) -> None:
    with pytest.raises(DisplayParamError, match="params.driver: v1 I2C output devices"):
        build_display_message("add", params, api="v1")


def test_v1_i2c_write_name_is_optional() -> None:
    _, write, _ = build_display_message(
        "write",
        {"display_class": "oled", "driver": "SSD1306", "i2c": {"address": 0x3C},
         "message": "hi"},
        api="v1",
    )
    assert "i2cDeviceName" not in write["reqI2cDeviceOutWrite"]  # matched by address


def test_v1_char_lcd_pins_become_integers_and_write_by_address() -> None:
    _, add, _ = build_display_message("add", LCD, api="v1")
    init = _roundtrip("v1", "wippersnapper.signal.v1.I2CRequest", add).req_i2c_device_init
    assert (init.i2c_bus_init_req.i2c_pin_scl, init.i2c_bus_init_req.i2c_pin_sda) == (34, 33)
    _, write, _ = build_display_message(
        "write",
        {"display_class": "char_lcd", "driver": "charlcd", "i2c": {"address": 0x20},
         "message": "hi", "enable_backlight": True},
        api="v1",
    )
    out = _roundtrip("v1", "wippersnapper.signal.v1.I2CRequest", write).req_i2c_device_out_write
    assert out.i2c_device_address == 0x20 and out.write_char_lcd.message == "hi"
    assert out.write_char_lcd.enable_backlight is True


def test_v1_has_no_modify_or_mux() -> None:
    with pytest.raises(DisplayParamError, match="no display Modify"):
        build_display_message("modify", TFT, api="v1")
    with pytest.raises(DisplayParamError, match="params.i2c.mux_address"):
        build_display_message("add", LED, api="v1")


# --------------------------------------------------------------------------- #
# parameter errors name the parameter                                         #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("action", "params", "match"),
    [
        ("add", {**TFT, "spi": {"pin_cs": "D42"}}, r"params\.pin_sck: required"),
        ("write", {"spi": {"pin_cs": "D42"}, "message": "x"}, r"params\.pin_sck: required"),
        ("add", {**LED, "i2c": {"pin_scl": "D4", "pin_sda": "D3", "address": 0x70,
                                "mux_channel": 3}},
         r"params\.i2c\.mux_channel: needs i2c\.mux_address"),
        ("modify", {**TFT, "previous": {"spi": {**TFT["spi"], "pin_cz": "D1"}}},
         r"params\.previous\.spi\.pin_cz: unknown parameter"),
        ("modify", {**TFT, "previous": {"i2c": {"pin_scl": "D4", "adress": 1}}},
         r"params\.previous\.i2c\.adress: unknown parameter"),
        ("add", {**TFT, "colour": "red"}, r"params\.colour: unknown parameter"),
        ("add", {**TFT, "spi": {**TFT["spi"], "pin_dcx": "D1"}}, r"params\.spi\.pin_dcx"),
        ("add", {**TFT, "display_class": "lcd"}, r"params\.display_class"),
        ("add", {**OLED, "i2c": {"pin_scl": "SCL", "pin_sda": "SDA"}}, r"params\.address"),
        ("add", {**TFT, "width": "240"}, r"params\.width: integer required"),
        ("add", {**TFT, "rotation": 4}, r"params\.rotation: 4 out of range"),
        ("add", {k: v for k, v in TFT.items() if k != "spi"}, r"params\.spi / params\.i2c"),
        ("write", {"spi": TFT["spi"]}, r"params\.message: required"),
        ("add", {**EPD, "mode": "sepia"}, r"params\.mode"),
    ],
)
def test_param_errors_name_the_field(action: str, params: dict, match: str) -> None:
    with pytest.raises(DisplayParamError, match=match):
        build_display_message(action, params)


# --------------------------------------------------------------------------- #
# #44 review follow-ups (A-24, A-26, A-28)                                    #
# --------------------------------------------------------------------------- #
V1_TFT = {**TFT, "spi": {"pin_sck": "D36", "pin_mosi": "D35", "pin_cs": "D42",
                         "pin_dc": "D40", "pin_rst": "D41"}}
V1_EPD = {**{k: v for k, v in EPD.items() if k != "panel"}, "driver": "SSD1680",
          "spi": {"pin_cs": "D9", "pin_dc": "D10", "pin_sram_cs": "D6", "pin_busy": "D7"}}


@pytest.mark.parametrize(
    ("params", "missing"),
    [(V1_TFT, k) for k in ("pin_cs", "pin_dc", "pin_mosi", "pin_sck")]
    + [(V1_EPD, k) for k in ("pin_cs", "pin_dc")],
)
def test_v1_spi_add_requires_the_pins_the_firmware_parses(
    params: dict[str, Any], missing: str
) -> None:
    spi = {k: v for k, v in params["spi"].items() if k != missing}
    with pytest.raises(DisplayParamError, match=rf"params\.{missing}: required"):
        build_display_message("add", {**params, "spi": spi}, api="v1")


@pytest.mark.parametrize("pin", ["GPIO9", "9", "SCK", "d9", "D"])
def test_v1_spi_pins_must_be_d_numbers(pin: str) -> None:
    params = {**V1_TFT, "spi": {**V1_TFT["spi"], "pin_cs": pin}}
    with pytest.raises(DisplayParamError, match=r"params\.spi\.pin_cs: v1 firmware parses"):
        build_display_message("add", params, api="v1")


def test_v1_spi_optional_pins_and_unused_keys() -> None:
    _, tft, _ = build_display_message("add", {**V1_TFT, "spi": {
        k: v for k, v in V1_TFT["spi"].items() if k != "pin_rst"}}, api="v1")
    assert "pinRst" not in tft["displayAdd"]["spiTft"]
    # an EPD has no SCK/MOSI field in v1: a shared v1/v2 spi block still builds
    _, epd, _ = build_display_message(
        "add", {**V1_EPD, "spi": {**V1_EPD["spi"], "pin_sck": "SCK"}}, api="v1")
    assert epd["displayAdd"]["spiEpd"] == {
        "bus": 0, "pinCs": "D9", "pinDc": "D10", "pinSramCs": "D6", "pinBusy": "D7",
    }
    with pytest.raises(DisplayParamError, match=r"params\.spi\.pin_busy: v1 firmware"):
        build_display_message(
            "add", {**V1_EPD, "spi": {**V1_EPD["spi"], "pin_busy": "BUSY"}}, api="v1")


@pytest.mark.parametrize("layout", ["alpha.6", "alpha.5"])
def test_cs_less_spi_display_is_symmetric(layout: str) -> None:
    """Firmware #1197 sameDisplayDescriptor: two CS-less SPI descriptors are the
    same display, so a CS-less Add can be written, removed and modified."""
    spi = {k: v for k, v in TFT["spi"].items() if k != "pin_cs"}
    _, add, _ = build_display_message("add", {**TFT, "spi": spi}, proto=layout)
    _, write, _ = build_display_message("write", {"spi": spi, "message": "x"}, proto=layout)
    _, remove, _ = build_display_message("remove", {"spi": spi}, proto=layout)
    _, modify, _ = build_display_message("modify", {**TFT, "spi": spi}, proto=layout)
    key = "descriptor" if layout == "alpha.6" else "interfaceType"
    desc = add["add"][key]
    assert "pinCs" not in desc["spi"]["spi"]
    assert write["write"]["descriptor"] == desc
    assert remove["remove"]["descriptor"] == desc
    assert modify["modify"]["remove"]["descriptor"] == desc
