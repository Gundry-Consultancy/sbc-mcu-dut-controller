"""Board identity parsing (esptool v4 / v5 / 802.15.4 chips) and comparison."""

from __future__ import annotations

import pytest

from hil_controller.adapters.board_identity import (
    MATCH,
    MISMATCH,
    UNREADABLE,
    UNRECORDED,
    compare_identity,
    normalize_chip,
    normalize_mac,
    parse_base_mac,
    parse_chip,
    resolve_identity_mode,
)

ESPTOOL_V4_ESP32 = """esptool.py v4.7.0
Serial port /dev/serial/by-path/platform-3f980000.usb-usb-0:1.3:1.0-port0
Connecting....
Chip is ESP32-D0WD-V3 (revision v3.1)
Features: WiFi, BT, Dual Core, 240MHz, VRef calibration in efuse, Coding Scheme None
Crystal is 40MHz
MAC: cc:db:a7:0c:73:a0
Uploading stub...
Running stub...
Stub running...
MAC: cc:db:a7:0c:73:a0
Staying in bootloader.
"""

ESPTOOL_V5_S3 = """esptool v5.1.0
Connected to ESP32-S3 on /dev/ttyACM0:
Chip type:          ESP32-S3 (QFN56) (revision v0.2)
Features:           Wi-Fi, BT 5 (LE), Dual Core + LP Core, 240MHz, Embedded PSRAM 2MB
Crystal frequency:  40MHz
USB mode:           USB-Serial/JTAG
MAC:                f4:12:fa:5a:35:b4

Stub flasher running.

MAC:                f4:12:fa:5a:35:b4

Staying in bootloader.
"""

ESPTOOL_V4_C6 = """esptool.py v4.8.1
Connecting...
Chip is ESP32-C6 (QFN40) (revision v0.1)
Features: WiFi 6, BT 5, IEEE802.15.4
Crystal is 40MHz
MAC: 40:4c:ca:ff:fe:5a:75:04
BASE MAC: 40:4c:ca:5a:75:04
MAC_EXT: ff:fe
Uploading stub...
Running stub...
Stub running...
MAC: 40:4c:ca:ff:fe:5a:75:04
"""

ESPTOOL_V5_C5_EUI64_ONLY = """Connected to ESP32-C5 on /dev/ttyACM1:
Chip type:          ESP32-C5 (QFN32) (revision v1.0)
MAC:                d0:cf:13:ff:fe:eb:37:f8
"""

ESPTOOL_V4_S2_NO_STUB = """esptool.py v4.7.0
Chip is ESP32-S2FNR2 (revision v0.0)
Features: WiFi, Embedded Flash 4MB, Embedded PSRAM 2MB
Crystal is 40MHz
MAC: 84:f7:03:ed:97:82
"""


@pytest.mark.parametrize(
    ("text", "mac", "chip"),
    [
        (ESPTOOL_V4_ESP32, "cc:db:a7:0c:73:a0", "esp32"),
        (ESPTOOL_V5_S3, "f4:12:fa:5a:35:b4", "esp32s3"),
        (ESPTOOL_V4_C6, "40:4c:ca:5a:75:04", "esp32c6"),
        (ESPTOOL_V5_C5_EUI64_ONLY, "d0:cf:13:eb:37:f8", "esp32c5"),
        (ESPTOOL_V4_S2_NO_STUB, "84:f7:03:ed:97:82", "esp32s2"),
        ("Failed to connect to ESP32: No serial data received.", None, None),
    ],
)
def test_parse_identity(text: str, mac: str | None, chip: str | None) -> None:
    assert parse_base_mac(text) == mac
    assert parse_chip(text) == chip


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("CC:DB:A7:0C:73:A0", "cc:db:a7:0c:73:a0"),
        ("cc-db-a7-0c-73-a0", "cc:db:a7:0c:73:a0"),
        ("404CCA5A7504", "40:4c:ca:5a:75:04"),
        ("40:4c:ca:ff:fe:5a:75:04", "40:4c:ca:5a:75:04"),
        ("", None),
        (None, None),
    ],
)
def test_normalize_mac(raw: str | None, want: str | None) -> None:
    assert normalize_mac(raw) == want


@pytest.mark.parametrize("raw", ["5890006709", "zz:db:a7:0c:73:a0", "cc:db:a7:0c:73"])
def test_normalize_mac_rejects(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_mac(raw)


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("ESP32-D0WD-V3", "esp32"),
        ("ESP32-PICO-V3-02", "esp32"),
        ("ESP32-S2FNR2", "esp32s2"),
        ("ESP32-S3 (QFN56)", "esp32s3"),
        ("esp32-c6", "esp32c6"),
        ("ESP32-C61", "esp32c61"),
        ("ESP8266EX", "esp8266"),
        ("auto", None),
        ("", None),
    ],
)
def test_normalize_chip(raw: str, want: str | None) -> None:
    assert normalize_chip(raw) == want


def test_compare_match_case_and_separator_insensitive() -> None:
    check = compare_identity(
        port="/dev/ttyUSB0", text=ESPTOOL_V4_ESP32, expected_mac="CC-DB-A7-0C-73-A0",
        expected_chip="ESP32",
    )
    assert check.verdict == MATCH


def test_compare_mismatch_message() -> None:
    check = compare_identity(
        port="/dev/ttyUSB0", text=ESPTOOL_V4_ESP32, expected_mac="10:06:1c:18:cd:74"
    )
    assert check.verdict == MISMATCH
    assert check.detail == (
        "wrong board at /dev/ttyUSB0: expected 10:06:1c:18:cd:74, saw cc:db:a7:0c:73:a0"
    )


def test_compare_chip_mismatch_without_mac() -> None:
    check = compare_identity(port="p", text=ESPTOOL_V5_S3, expected_chip="esp32s2")
    assert check.verdict == MISMATCH
    assert "expected chip esp32s2, saw esp32s3" in check.detail


def test_compare_unrecorded_suggests_patch() -> None:
    check = compare_identity(port="p", text=ESPTOOL_V4_C6)
    assert check.verdict == UNRECORDED
    out = check.as_dict("mcu-feather-oled-fw-128x32")
    assert out["record_with"] == {
        "method": "PATCH",
        "path": "/v1/devices/mcu-feather-oled-fw-128x32",
        "json": {"mac": "40:4c:ca:5a:75:04", "chip": "esp32c6"},
    }


def test_compare_unreadable() -> None:
    check = compare_identity(
        port="p", text="A fatal error occurred", expected_mac="aa:bb:cc:dd:ee:ff"
    )
    assert check.verdict == UNREADABLE


@pytest.mark.parametrize(
    ("value", "mac", "want"),
    [
        (None, None, "off"),
        ("", "aa:bb:cc:dd:ee:ff", "enforce"),
        ("auto", "", "off"),
        ("AUTO", "aa:bb:cc:dd:ee:ff", "enforce"),
        ("enforce", None, "enforce"),
        ("observe", "aa:bb:cc:dd:ee:ff", "observe"),
        ("off", "aa:bb:cc:dd:ee:ff", "off"),
        (True, None, "enforce"),
        (False, "aa:bb:cc:dd:ee:ff", "off"),
    ],
)
def test_resolve_identity_mode(value: object, mac: str | None, want: str) -> None:
    assert resolve_identity_mode(value, mac) == want


def test_resolve_identity_mode_rejects_unknown() -> None:
    with pytest.raises(ValueError, match="verify_identity must be one of"):
        resolve_identity_mode("strict", None)
