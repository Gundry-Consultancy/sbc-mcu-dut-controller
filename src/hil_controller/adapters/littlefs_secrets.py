"""``secrets.json`` in a LittleFS image, for ESP boards with no USB drive.

WipperSnapper Arduino on the Huzzah32, Feather ESP32 V2, QT Py ESP32 Pico,
ESP32-C3 / C5 / C6 and friends has no USB mass storage. It mounts LittleFS
(``LittleFS.begin()``, the partition labelled ``spiffs``) and reads
``/secrets.json`` from the root (``src/provisioning/littlefs/
WipperSnapper_LittleFS.cpp`` on ``migrate-api-v2``; the JSON is the same one
the MSC boards read). Adafruit's web installer provisions those boards by
writing a LittleFS image holding that file at the filesystem partition's
offset; this module builds the same image so a firmware-bench job can do it
with esptool.

* :func:`build_littlefs_image` / :func:`read_littlefs_image` — build and parse
  an image with the ``littlefs-python`` package. The geometry matches
  PlatformIO's ``mklittlefs`` for ESP32 (4096-byte blocks, 256-byte pages,
  ``name_max`` 32, on-disk version 2.0), which arduino-esp32's ``esp_littlefs``
  mounts. The image spans the whole partition: ``esp_littlefs`` refuses a
  superblock whose block count differs from the partition's.
* :func:`resolve_fs_partition` — where to write it: an explicit stage
  ``fs_offset`` / ``fs_size``, else the partition table inside the firmware
  image being flashed (a merged image at 0x0 carries it at 0x8000), else the
  per-board offsets from Adafruit's Wippersnapper_Boards definitions
  (:data:`WS_LITTLEFS_BOARDS`).
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: mklittlefs / esp_littlefs geometry for ESP32-family boards.
LFS_BLOCK_SIZE = 4096
LFS_PAGE_SIZE = 256
LFS_NAME_MAX = 32
#: On-disk format 2.0: every esp_littlefs release can mount it.
LFS_DISK_VERSION = 0x00020000

#: ESP-IDF partition table: at 0x8000 in a merged image, 32-byte entries.
PARTITION_TABLE_OFFSET = 0x8000
PARTITION_TABLE_MAX = 0xC00
_PART_MAGIC = b"\xaa\x50"
_PART_MD5_MAGIC = b"\xeb\xeb"
_PART_ENTRY = struct.Struct("<2sBBII16sI")
_TYPE_DATA = 0x01
_SUBTYPE_FAT = 0x81
_SUBTYPE_SPIFFS = 0x82
_SUBTYPE_LITTLEFS = 0x83


class LittlefsSecretsError(RuntimeError):
    """The image could not be built or no filesystem partition was found."""


@dataclass(frozen=True)
class FsPartition:
    """Where the LittleFS image goes, and how its location was found."""

    offset: int
    size: int
    label: str = ""
    source: str = ""

    def describe(self) -> str:
        label = f" '{self.label}'" if self.label else ""
        return f"0x{self.offset:X} size 0x{self.size:X}{label} (from {self.source})"


#: The ``esptool`` block of each LittleFS board in adafruit/Wippersnapper_Boards
#: (``boards/<board>/definition.json``: ``offset`` / ``fileSystemSize``). Keys
#: are normalised names (lowercase alphanumerics): the WS board name and the
#: arduino build target without its ``wippersnapper`` / ``adafruit`` prefix.
WS_LITTLEFS_BOARDS: dict[str, tuple[int, int]] = {
    # 4 MB ESP32 / C3 / C6 / C5 boards: 128 KiB at the end of flash.
    "featheresp32": (0x3D0000, 131072),
    "sparklemotionesp32": (0x3D0000, 131072),
    "sparklemotionminiesp32": (0x3D0000, 131072),
    "sparklemotionstickesp32": (0x3D0000, 131072),
    "qtpyesp32c3": (0x3D0000, 131072),
    "dfrobotbeetleesp32c3": (0x3D0000, 131072),
    "featheresp32c6": (0x3D0000, 131072),
    "esp32c5devkitc1n8r4": (0x3D0000, 131072),
    "espressifesp32c5devkitc1n8r4": (0x3D0000, 131072),
    # 8 MB ESP32 (PICO-V3-02 / PICO-MINI) boards: 1.5 MiB.
    "featheresp32v2": (0x670000, 1572864),
    "itsybitsyesp32": (0x670000, 1572864),
    "qtpyesp32": (0x670000, 1572864),
    "qtpyesp32pico": (0x670000, 1572864),
}
#: Other names a device record may use for those boards (model text).
_BOARD_ALIASES = {
    "huzzah32": "featheresp32",
    "featherhuzzah32": "featheresp32",
    "featherhuzzahesp32": "featheresp32",
    "featheresp32huzzah32": "featheresp32",
}


def _norm_board(text: str) -> str:
    norm = re.sub(r"[^0-9a-z]", "", (text or "").lower())
    for prefix in ("wippersnapper", "adafruit"):
        if norm.startswith(prefix) and norm != prefix:
            norm = norm[len(prefix):]
    return norm


def board_fs_partition(device: dict[str, Any] | None) -> FsPartition | None:
    """The WS boards-definition partition for *device*, by exact name match.

    Checks ``build_target``, then ``model``, then ``id``; names match whole
    (``feather_esp32`` never matches ``feather_esp32s2``).
    """
    for key in ("build_target", "model", "id"):
        raw = str((device or {}).get(key) or "")
        if not raw:
            continue
        name = _norm_board(raw)
        name = _BOARD_ALIASES.get(name, name)
        if name in WS_LITTLEFS_BOARDS:
            offset, size = WS_LITTLEFS_BOARDS[name]
            return FsPartition(offset, size, "spiffs", f"WS boards definition for {raw!r}")
    return None


def parse_partition_table(data: bytes) -> list[dict[str, Any]]:
    """Entries of an ESP-IDF binary partition table (stops at the end marker)."""
    entries: list[dict[str, Any]] = []
    for pos in range(0, min(len(data), PARTITION_TABLE_MAX), _PART_ENTRY.size):
        chunk = data[pos : pos + _PART_ENTRY.size]
        if len(chunk) < _PART_ENTRY.size:
            break
        magic, ptype, subtype, offset, size, label, flags = _PART_ENTRY.unpack(chunk)
        if magic == _PART_MD5_MAGIC:
            continue
        if magic != _PART_MAGIC:
            break
        entries.append(
            {
                "type": ptype,
                "subtype": subtype,
                "offset": offset,
                "size": size,
                "label": label.split(b"\x00", 1)[0].decode("ascii", "replace"),
                "flags": flags,
            }
        )
    return entries


def fs_partition_from_table(entries: list[dict[str, Any]], source: str) -> FsPartition | None:
    """The LittleFS partition: data/littlefs, else data/spiffs (WS uses ``spiffs``)."""
    data_parts = [e for e in entries if e["type"] == _TYPE_DATA]
    for subtype in (_SUBTYPE_LITTLEFS, _SUBTYPE_SPIFFS):
        for e in data_parts:
            if e["subtype"] == subtype:
                return FsPartition(e["offset"], e["size"], e["label"], source)
    return None


def fs_partition_from_image(path: str | Path, image_offset: int = 0) -> FsPartition | None:
    """Find the filesystem partition in a firmware file on this machine.

    A merged image flashed at 0x0 holds the table at 0x8000; a bare
    ``partitions.bin`` starts with it. Any other file gives None.
    """
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    candidates = []
    if raw[:2] == _PART_MAGIC:
        candidates.append(raw[:PARTITION_TABLE_MAX])
    if image_offset == 0 and len(raw) > PARTITION_TABLE_OFFSET:
        end = PARTITION_TABLE_OFFSET + PARTITION_TABLE_MAX
        candidates.append(raw[PARTITION_TABLE_OFFSET:end])
    for table in candidates:
        found = fs_partition_from_table(
            parse_partition_table(table), f"partition table in {Path(path).name}"
        )
        if found is not None:
            return found
    return None


def _int(value: Any) -> int:
    return int(value, 0) if isinstance(value, str) else int(value)


def resolve_fs_partition(
    *,
    stage: dict[str, Any],
    device: dict[str, Any] | None,
    firmware_path: str = "",
    firmware_offset: int = 0,
) -> tuple[FsPartition, list[str]]:
    """Pick the LittleFS partition; returns it and any notes worth logging.

    Order: the stage's ``fs_offset`` (+ ``fs_size``, else the size the table or
    board definition gives), the firmware's own partition table, the WS boards
    definition. A firmware table that disagrees with the board definition wins
    (the image being flashed is what the board will mount) and is noted.
    """
    notes: list[str] = []
    from_image = None
    if firmware_path:
        from_image = fs_partition_from_image(firmware_path, firmware_offset)
    from_board = board_fs_partition(device)
    if from_image and from_board and (from_image.offset, from_image.size) != (
        from_board.offset,
        from_board.size,
    ):
        notes.append(
            f"firmware partition table ({from_image.describe()}) differs from the WS "
            f"boards definition ({from_board.describe()}); using the firmware's"
        )
    found = from_image or from_board
    if stage.get("fs_offset") is not None:
        offset = _int(stage["fs_offset"])
        if stage.get("fs_size") is not None:
            size = _int(stage["fs_size"])
        elif found is not None:
            size = found.size
        else:
            raise LittlefsSecretsError("fs_offset given without fs_size, and no table to size it")
        found = FsPartition(offset, size, "", "stage fs_offset/fs_size")
    if found is None:
        raise LittlefsSecretsError(
            "no LittleFS partition: the firmware image has no partition table with a "
            "spiffs/littlefs data partition, the device is not in the WS boards table, "
            "and the stage sets no fs_offset/fs_size"
        )
    if found.size <= 0 or found.size % LFS_BLOCK_SIZE or found.offset % LFS_BLOCK_SIZE:
        raise LittlefsSecretsError(
            f"filesystem partition {found.describe()} is not {LFS_BLOCK_SIZE}-byte aligned"
        )
    return found, notes


def splice_image(firmware: bytes, fs_image: bytes, rel_offset: int) -> bytes:
    """*firmware* with *fs_image* written at *rel_offset* (bytes from its start).

    The secrets are merged into the firmware so one ``write_flash`` writes
    both, in one esptool session on every chip. A firmware shorter than the
    filesystem offset is padded with 0xFF (erased flash); one that already
    reaches into the filesystem region (a merged image filled to flash size)
    has that region replaced.
    """
    if rel_offset < 0:
        raise LittlefsSecretsError(
            "the filesystem partition starts before the firmware image's flash offset"
        )
    out = bytearray(firmware)
    end = rel_offset + len(fs_image)
    if len(out) < end:
        out += b"\xff" * (end - len(out))
    out[rel_offset:end] = fs_image
    return bytes(out)


#: secrets.json keys whose values are credentials (masked in assets / logs).
_SECRET_KEY_PARTS = ("key", "pass", "token", "secret")


def mask_secrets_doc(doc: Any) -> Any:
    """A copy of a secrets.json document with credential values masked (last 4).

    Keys naming a key / password / token / secret are masked whatever their
    length; usernames, SSIDs and broker routing stay readable.
    """
    from hil_controller.redact import mask_secret

    if isinstance(doc, dict):
        out: dict[str, Any] = {}
        for k, v in doc.items():
            if isinstance(v, str) and any(p in str(k).lower() for p in _SECRET_KEY_PARTS):
                out[k] = mask_secret(v)
            else:
                out[k] = mask_secrets_doc(v)
        return out
    if isinstance(doc, list):
        return [mask_secrets_doc(v) for v in doc]
    return doc


def _import_littlefs() -> Any:
    try:
        import littlefs
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise LittlefsSecretsError(
            "the littlefs-python package is not installed on the controller "
            "(pip install littlefs-python)"
        ) from exc
    return littlefs


def build_littlefs_image(files: dict[str, bytes | str], size: int) -> bytes:
    """A LittleFS image of exactly *size* bytes holding *files* at the root."""
    if size <= 0 or size % LFS_BLOCK_SIZE:
        raise LittlefsSecretsError(f"image size {size} is not a multiple of {LFS_BLOCK_SIZE}")
    littlefs = _import_littlefs()
    fs = littlefs.LittleFS(
        block_size=LFS_BLOCK_SIZE,
        block_count=size // LFS_BLOCK_SIZE,
        read_size=LFS_PAGE_SIZE,
        prog_size=LFS_PAGE_SIZE,
        name_max=LFS_NAME_MAX,
        disk_version=LFS_DISK_VERSION,
    )
    for name, body in files.items():
        data = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        with fs.open("/" + name.lstrip("/"), "wb") as fh:
            fh.write(data)
    fs.unmount()
    image = bytes(fs.context.buffer)
    if len(image) != size:
        raise LittlefsSecretsError(f"built {len(image)} bytes, expected {size}")
    return image


def read_littlefs_image(image: bytes) -> dict[str, bytes]:
    """Root files of a LittleFS image built by :func:`build_littlefs_image`."""
    littlefs = _import_littlefs()
    fs = littlefs.LittleFS(
        block_size=LFS_BLOCK_SIZE,
        block_count=len(image) // LFS_BLOCK_SIZE,
        read_size=LFS_PAGE_SIZE,
        prog_size=LFS_PAGE_SIZE,
        name_max=LFS_NAME_MAX,
        mount=False,
    )
    fs.context.buffer = bytearray(image)
    fs.mount()
    out: dict[str, bytes] = {}
    for name in fs.listdir("/"):
        with fs.open("/" + name, "rb") as fh:
            out[name] = fh.read()
    fs.unmount()
    return out
