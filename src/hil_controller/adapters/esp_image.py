"""ESP image header flash size vs the chip's flash (refuse an image too big for it).

Why: on the bench a plain ``qtpy_esp32s3`` app whose header says 8 MB was
written to a 4 MB QT Py ESP32-S3; the board then boot-looped off USB
(``device not accepting address``, error -110). esptool's ``write_flash``
keeps the header as built (``--flash-size keep``), so nothing stopped it.

An ESP32-family image starts with the 0xE9 magic; byte 3's high nibble is the
flash size the bootloader configures (0 = 1 MB, 1 = 2 MB, 2 = 4 MB, 3 = 8 MB,
4 = 16 MB, 5 = 32 MB, 6 = 64 MB, 7 = 128 MB). In a combined image written at
0x0 the second-stage bootloader (whose header decides) sits at the chip's
bootloader offset: 0x1000 on ESP32 / ESP32-S2, 0x2000 on ESP32-P4 / ESP32-C5,
0x0 on the others. Everything here is pure.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

ESP_IMAGE_MAGIC = 0xE9
#: Header flash-size codes (high nibble of byte 3) in MB.
FLASH_SIZE_CODES_MB = {0: 1, 1: 2, 2: 4, 3: 8, 4: 16, 5: 32, 6: 64, 7: 128}
#: Second-stage bootloader offset per esptool chip family (default 0x0).
BOOTLOADER_OFFSETS = {"esp32": 0x1000, "esp32s2": 0x1000, "esp32p4": 0x2000, "esp32c5": 0x2000}
MB = 1024 * 1024


def header_flash_bytes(header: bytes) -> int | None:
    """Flash size in bytes from an image header, or None (no 0xE9 magic / unknown code)."""
    if len(header) < 4 or header[0] != ESP_IMAGE_MAGIC:
        return None
    mb = FLASH_SIZE_CODES_MB.get(header[3] >> 4)
    return mb * MB if mb else None


def image_flash_bytes(
    path: str | Path, *, image_offset: int = 0, chip: str | None = None
) -> tuple[int, int] | None:
    """``(flash_bytes, header_position_in_file)`` of the header that decides, or None.

    An image written at the chip's bootloader offset or below is a combined
    image: its bootloader header is checked (at ``bootloader offset -
    image_offset``; with an unknown chip the first of 0x0 / 0x1000 / 0x2000
    holding the magic). Anything written higher (an app at 0x10000) is checked
    at its own first byte.
    """
    try:
        with open(path, "rb") as fh:
            data = fh.read(0x2000 + 16)
    except OSError:
        return None
    if chip:
        boot = BOOTLOADER_OFFSETS.get(str(chip), 0)
        positions = [boot - image_offset] if image_offset <= boot else [0]
    elif image_offset == 0:
        positions = [0, 0x1000, 0x2000]
    else:
        positions = [0]
    for pos in positions:
        if pos < 0:
            continue
        size = header_flash_bytes(data[pos : pos + 4])
        if size is not None:
            return size, pos
    return None


_NAME_FLASH_RE = re.compile(r"(?:^|[_\-\s(])n(4|8|16|32)(?:r\d+)?(?=$|[_\-\s)])")
_SIZE_RE = re.compile(r"^\s*(\d+)\s*(MB|M|KB|K)?\s*$", re.IGNORECASE)


def parse_size(value: Any) -> int | None:
    """``"4MB"`` / ``"4M"`` / ``4`` (MB) / ``"512KB"`` -> bytes; None when empty."""
    if value is None or value == "":
        return None
    m = _SIZE_RE.match(str(value))
    if not m:
        raise ValueError(f"not a flash size: {value!r} (expected e.g. 4MB)")
    n, unit = int(m.group(1)), (m.group(2) or "MB").upper()
    return n * 1024 if unit in ("KB", "K") else n * MB


def chip_flash_bytes_from_names(device: dict[str, Any] | None) -> int | None:
    """Flash size from an Espressif module code in the build target / model / id.

    ``qtpy_esp32s3_n4r2`` / ``QT Py ESP32-S3 N4R2`` -> 4 MB, ``..._n8r2`` -> 8 MB.
    None when no ``N<MB>`` code is present (most records: then set
    ``params.chip_flash_size``).
    """
    device = device or {}
    explicit = device.get("flash_size")
    if explicit:
        try:
            return parse_size(explicit)
        except ValueError:
            return None
    for key in ("build_target", "model", "id"):
        m = _NAME_FLASH_RE.search(str(device.get(key) or "").lower())
        if m:
            return int(m.group(1)) * MB
    return None


def esptool_patches_header(*, image_offset: int, header_pos: int, chip: str | None) -> bool:
    """Whether esptool's ``--flash-size`` would rewrite the deciding header.

    esptool (v4 / v5 ``_update_image_flash_params``) only patches an image
    written exactly at the chip's bootloader offset whose first bytes are the
    header. An app at 0x10000, or an ESP32 / S2 merged image at 0x0 (its
    bootloader at 0x1000 inside the file), is written unchanged.
    """
    if not chip:
        return False
    return header_pos == 0 and image_offset == BOOTLOADER_OFFSETS.get(chip, 0)


def esptool_flash_size_arg(size_bytes: int) -> str:
    """esptool's ``--flash-size`` value for *size_bytes* (``4MB``)."""
    return f"{size_bytes // MB}MB"
