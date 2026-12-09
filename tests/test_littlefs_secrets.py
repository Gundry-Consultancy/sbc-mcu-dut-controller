"""LittleFS secrets image: build + parse back, partition tables, per-board offsets."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

pytest.importorskip("littlefs")

from hil_controller.adapters.littlefs_secrets import (  # noqa: E402
    LFS_BLOCK_SIZE,
    LittlefsSecretsError,
    board_fs_partition,
    build_littlefs_image,
    fs_partition_from_image,
    parse_partition_table,
    read_littlefs_image,
    resolve_fs_partition,
    splice_image,
)


def _entry(ptype: int, subtype: int, offset: int, size: int, label: str) -> bytes:
    return struct.pack(
        "<2sBBII16sI", b"\xaa\x50", ptype, subtype, offset, size, label.encode(), 0
    )


def partition_table(fs_offset: int = 0x670000, fs_size: int = 0x180000) -> bytes:
    """An arduino-esp32 style 8 MB table (nvs, otadata, 2 OTA apps, spiffs, coredump)."""
    rows = [
        _entry(0x01, 0x02, 0x9000, 0x5000, "nvs"),
        _entry(0x01, 0x00, 0xE000, 0x2000, "otadata"),
        _entry(0x00, 0x10, 0x10000, 0x330000, "app0"),
        _entry(0x00, 0x11, 0x340000, 0x330000, "app1"),
        _entry(0x01, 0x82, fs_offset, fs_size, "spiffs"),
        _entry(0x01, 0x03, 0x7F0000, 0x10000, "coredump"),
        b"\xeb\xeb" + b"\xff" * 14 + b"\x00" * 16,  # MD5 row
    ]
    return b"".join(rows) + b"\xff" * 32


def merged_image(tmp_path: Path, table: bytes, app_len: int = 0x20000) -> Path:
    data = bytearray(b"\xff" * 0x10000)
    data[0x8000 : 0x8000 + len(table)] = table
    data += b"\xa5" * app_len
    path = tmp_path / "wippersnapper.feather_esp32_v2.littlefs.1.0.0.combined.bin"
    path.write_bytes(bytes(data))
    return path


SECRETS = {
    "io_username": "tester",
    "io_key": "aio_secretkeyvalue",
    "network_type_wifi": {"network_ssid": "bench-wifi", "network_password": "changeme"},
    "io_url": "192.168.1.10",
    "io_port": 1884,
}


def test_build_and_parse_back_secrets_json() -> None:
    body = json.dumps(SECRETS)
    image = build_littlefs_image({"secrets.json": body}, 131072)
    assert len(image) == 131072
    files = read_littlefs_image(image)
    assert list(files) == ["secrets.json"]
    assert json.loads(files["secrets.json"]) == SECRETS


def test_full_partition_size_feather_v2() -> None:
    image = build_littlefs_image({"secrets.json": "{}"}, 1572864)
    assert len(image) == 1572864
    assert read_littlefs_image(image) == {"secrets.json": b"{}"}


def test_image_superblock_is_mountable_by_esp_littlefs() -> None:
    """name_max <= esp_littlefs's 64 and on-disk version 2.0 (any esp_littlefs mounts)."""
    import littlefs

    image = build_littlefs_image({"secrets.json": "{}"}, 131072)
    fs = littlefs.LittleFS(
        block_size=LFS_BLOCK_SIZE, block_count=32, read_size=128, prog_size=128, mount=False
    )
    fs.context.buffer = bytearray(image)
    fs.mount()
    stat = fs.fs_stat()
    assert stat.name_max <= 64
    assert stat.disk_version == 0x00020000
    assert stat.block_size == 4096 and stat.block_count == 32


def test_build_rejects_unaligned_size() -> None:
    with pytest.raises(LittlefsSecretsError):
        build_littlefs_image({"secrets.json": "{}"}, 1000)


def test_parse_partition_table() -> None:
    entries = parse_partition_table(partition_table())
    assert [e["label"] for e in entries] == ["nvs", "otadata", "app0", "app1", "spiffs", "coredump"]
    spiffs = entries[4]
    assert (spiffs["type"], spiffs["subtype"], spiffs["offset"], spiffs["size"]) == (
        1, 0x82, 0x670000, 0x180000,
    )


def test_fs_partition_from_merged_image(tmp_path: Path) -> None:
    part = fs_partition_from_image(merged_image(tmp_path, partition_table()))
    assert part is not None
    assert (part.offset, part.size, part.label) == (0x670000, 0x180000, "spiffs")


def test_fs_partition_from_bare_partitions_bin(tmp_path: Path) -> None:
    path = tmp_path / "partitions.bin"
    path.write_bytes(partition_table(0x3D0000, 0x20000))
    part = fs_partition_from_image(path, image_offset=0x8000)
    assert part is not None and (part.offset, part.size) == (0x3D0000, 0x20000)


def test_app_only_image_has_no_table(tmp_path: Path) -> None:
    path = tmp_path / "app.bin"
    path.write_bytes(b"\xe9" + b"\x00" * 0x20000)
    assert fs_partition_from_image(path, image_offset=0x10000) is None


@pytest.mark.parametrize(
    ("device", "offset", "size"),
    [
        ({"build_target": "feather_esp32_v2"}, 0x670000, 1572864),
        ({"model": "Feather ESP32 V2"}, 0x670000, 1572864),
        ({"model": "Huzzah32"}, 0x3D0000, 131072),
        ({"build_target": "wippersnapper_feather_esp32"}, 0x3D0000, 131072),
        ({"model": "Feather ESP32-C6"}, 0x3D0000, 131072),
        ({"build_target": "wippersnapper_qtpy_esp32c3"}, 0x3D0000, 131072),
        ({"build_target": "espressif_esp32c5_devkitc_1_n8r4"}, 0x3D0000, 131072),
        ({"model": "QT Py ESP32 Pico"}, 0x670000, 1572864),
    ],
)
def test_board_offsets(device: dict, offset: int, size: int) -> None:
    part = board_fs_partition(device)
    assert part is not None and (part.offset, part.size) == (offset, size)


@pytest.mark.parametrize(
    "device",
    [
        {"build_target": "feather_esp32s2"},  # MSC board: never matched by prefix
        {"model": "Feather ESP32-S3 Reverse TFT"},
        {"model": "FireBeetle 2 ESP32-C5"},  # not in WS boards: needs the firmware table
        {},
    ],
)
def test_board_offsets_unknown(device: dict) -> None:
    assert board_fs_partition(device) is None


def test_resolve_prefers_firmware_table_and_notes_disagreement(tmp_path: Path) -> None:
    fw = merged_image(tmp_path, partition_table(0x3E0000, 0x10000))
    part, notes = resolve_fs_partition(
        stage={}, device={"model": "Huzzah32"}, firmware_path=str(fw)
    )
    assert (part.offset, part.size) == (0x3E0000, 0x10000)
    assert notes and "differs" in notes[0]


def test_resolve_stage_override_and_board_fallback() -> None:
    part, _ = resolve_fs_partition(stage={"fs_offset": "0x300000", "fs_size": 65536}, device={})
    assert (part.offset, part.size, part.source) == (0x300000, 65536, "stage fs_offset/fs_size")
    part, _ = resolve_fs_partition(stage={}, device={"build_target": "feather_esp32_v2"})
    assert part.offset == 0x670000


def test_resolve_nothing_found() -> None:
    with pytest.raises(LittlefsSecretsError, match="no LittleFS partition"):
        resolve_fs_partition(stage={}, device={"model": "Metro ESP32-S2"})


def test_splice_into_merged_image(tmp_path: Path) -> None:
    """The FS image lands at its offset in a copy of the merged firmware (padded 0xFF)."""
    fw = merged_image(tmp_path, partition_table(0x3D0000, 0x20000))
    original = fw.read_bytes()
    fs_image = build_littlefs_image({"secrets.json": "{}"}, 0x20000)
    out = splice_image(original, fs_image, 0x3D0000)
    assert len(out) == 0x3D0000 + 0x20000
    assert out[: len(original)] == original
    assert out[len(original) : 0x3D0000] == b"\xff" * (0x3D0000 - len(original))
    assert read_littlefs_image(out[0x3D0000:]) == {"secrets.json": b"{}"}


def test_splice_overwrites_existing_fs_region() -> None:
    fw = b"\x11" * 0x40000
    out = splice_image(fw, b"\x22" * 0x10000, 0x20000)
    assert len(out) == 0x40000
    assert out[0x20000:0x30000] == b"\x22" * 0x10000
    assert out[0x30000:] == b"\x11" * 0x10000

