"""secrets_storage: which boards read secrets.json from LittleFS, and how a
caller's write_secrets_msc is rewritten for them (no littlefs-python needed)."""

from __future__ import annotations

import pytest

from hil_controller.adapters.littlefs_secrets import (
    apply_secrets_storage,
    board_fs_partition,
    ws_secrets_storage,
)


@pytest.mark.parametrize(
    ("device", "want"),
    [
        # The bench's ESP device records (run/topology.yaml models), as written.
        ({"model": "Huzzah32 ESP32 Feather v1"}, "littlefs"),
        ({"model": "Feather ESP32 V2"}, "littlefs"),
        ({"model": "Feather ESP32-C6"}, "littlefs"),
        ({"model": "DFRobot FireBeetle 2 ESP32-C5"}, "littlefs"),
        ({"model": "QT Py ESP32 Pico"}, "littlefs"),
        ({"model": "QT Py ESP32-C3"}, "littlefs"),
        ({"model": "Metro ESP32-S2"}, "msc"),
        ({"model": "Feather ESP32-S2"}, "msc"),
        ({"model": "Feather ESP32-S2 TFT"}, "msc"),
        ({"model": "Feather ESP32-S3 TFT"}, "msc"),
        ({"model": "QT Py ESP32-S3 No PSRAM"}, "msc"),
        ({"model": "QT Py ESP32-S3 (4MB Flash 2MB PSRAM)", "build_target": "qtpy_esp32s3_n4r2"},
         "msc"),
        ({"model": "ESP32-P4 Function EV Board"}, "msc"),
        ({"model": "Raspberry Pi Pico W"}, "msc"),
        ({"model": "PyPortal M4 Titano", "flasher": "uf2-msc"}, "msc"),
        # The record's chip wins over the model text.
        ({"model": "Mystery board", "chip": "esp32c6"}, "littlefs"),
        ({"model": "Feather ESP32", "chip": "esp32s3"}, "msc"),
        # A non-esptool flasher never flips, whatever the model says.
        ({"model": "Feather ESP32 V2", "flasher": "pio"}, "msc"),
        ({"model": "Unknown"}, "msc"),
    ],
)
def test_ws_secrets_storage_by_board(device: dict, want: str) -> None:
    assert ws_secrets_storage(device)[0] == want


def test_huzzah32_model_resolves_the_board_table_partition() -> None:
    part = board_fs_partition({"model": "Huzzah32 ESP32 Feather v1"})
    assert part is not None and (part.offset, part.size) == (0x3D0000, 131072)


#: The WS-Arduino CI chain (hil-test-suite.yml / examples/mcp/pr1014-*.json).
CI_CHAIN = [
    {"type": "enter_bootloader"},
    {"type": "erase", "before": "no_reset", "after": "no_reset"},
    {"type": "flash", "offset": "0x0", "before": "no_reset", "after": "no_reset"},
    {"type": "verify", "before": "no_reset", "after": "no_reset"},
    {"type": "power_cycle"},
    {"type": "write_secrets_msc"},
    {"type": "power_cycle"},
    {"type": "verify_checkin"},
]
HUZZAH = {"id": "mcu-feather-oled-fw-128x64", "model": "Huzzah32 ESP32 Feather v1"}
QTPY_S3 = {"id": "mcu-qtpy", "model": "QT Py ESP32-S3 No PSRAM"}


def test_auto_merges_msc_secrets_into_the_flash_for_a_no_drive_board() -> None:
    out, notes = apply_secrets_storage([dict(s) for s in CI_CHAIN], HUZZAH)
    types = [s["type"] for s in out]
    assert types == [
        "enter_bootloader", "erase", "flash", "verify", "power_cycle", "verify_checkin"
    ]
    assert out[2]["littlefs_secrets"] is True
    assert notes and "merged into flash stage 3" in notes[0]
    assert CI_CHAIN[2].get("littlefs_secrets") is None  # input untouched


def test_auto_leaves_usb_drive_boards_and_msc_mode_alone() -> None:
    for device, mode in ((QTPY_S3, "auto"), (HUZZAH, "msc")):
        out, notes = apply_secrets_storage([dict(s) for s in CI_CHAIN], device, mode=mode)
        assert out == CI_CHAIN and notes == []


def test_littlefs_mode_converts_any_board() -> None:
    out, _ = apply_secrets_storage([dict(s) for s in CI_CHAIN], QTPY_S3, mode="littlefs")
    assert "write_secrets_msc" not in [s["type"] for s in out]


def test_without_a_flash_the_secrets_stage_is_written_on_its_own() -> None:
    stages = [
        {"type": "power_cycle"},
        {"type": "write_secrets_msc", "io_url": "io.adafruit.com", "io_port": 8883,
         "msc_filter": "x", "secrets_extra": {"a": 1}},
        {"type": "power_cycle"},
    ]
    out, notes = apply_secrets_storage(stages, HUZZAH)
    assert out[1] == {
        "type": "write_secrets_littlefs", "io_url": "io.adafruit.com", "io_port": 8883,
        "secrets_extra": {"a": 1},
    }
    assert [s["type"] for s in out] == ["power_cycle", "write_secrets_littlefs", "power_cycle"]
    assert "its own esptool session" in notes[0]


def test_merge_carries_broker_overrides_and_skips_foreign_flashes() -> None:
    stages = [
        {"type": "flash", "offset": "0x0"},
        {"type": "flash", "path": "/tmp/other.bin", "offset": "0x10000"},  # not the job's
        {"type": "power_cycle"},
        {"type": "write_secrets_msc", "io_url": "10.0.0.5", "io_port": 1884},
    ]
    out, _ = apply_secrets_storage(stages, HUZZAH)
    assert out[0] == {"type": "flash", "offset": "0x0", "littlefs_secrets": True,
                      "io_url": "10.0.0.5", "io_port": 1884}
    assert "littlefs_secrets" not in out[1]
    assert [s["type"] for s in out] == ["flash", "flash", "power_cycle"]


def test_secrets_storage_rejects_unknown_modes() -> None:
    with pytest.raises(ValueError, match="secrets_storage must be one of"):
        apply_secrets_storage([dict(s) for s in CI_CHAIN], HUZZAH, mode="fat")
