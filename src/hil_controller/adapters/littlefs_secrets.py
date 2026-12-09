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
    (``feather_esp32`` never matches ``feather_esp32s2``). The one exception is
    ``huzzah32`` anywhere in the name (``Huzzah32 ESP32 Feather v1``): every
    Huzzah32 is the 4 MB classic Feather ESP32.
    """
    for key in ("build_target", "model", "id"):
        raw = str((device or {}).get(key) or "")
        if not raw:
            continue
        name = _norm_board(raw)
        name = _BOARD_ALIASES.get(name, name)
        if name not in WS_LITTLEFS_BOARDS and "huzzah32" in name:
            name = "featheresp32"
        if name in WS_LITTLEFS_BOARDS:
            offset, size = WS_LITTLEFS_BOARDS[name]
            return FsPartition(offset, size, "spiffs", f"WS boards definition for {raw!r}")
    return None


#: esptool chip families with no USB-OTG peripheral. A WipperSnapper Arduino
#: build there cannot present a USB drive, so it reads secrets.json from
#: LittleFS. (ESP32-S2 / S3 / P4 have OTG: TinyUSB + FAT drive.)
NO_USB_DRIVE_FAMILIES = frozenset(
    {"esp32", "esp32c2", "esp32c3", "esp32c5", "esp32c6", "esp32c61", "esp32h2"}
)
#: An ESP32 part named in model text: ``ESP32``, ``ESP32-C6``, ``ESP32-S3``,
#: ``ESP32-PICO`` (classic). Not ``ESP32S3`` glued to other words.
_MODEL_CHIP_RE = re.compile(r"(?<![0-9a-z])esp32(?:-?[a-z]\d{1,2})?(?![0-9a-z])", re.I)
#: ``params.secrets_storage`` values.
SECRETS_STORAGE_MODES = ("auto", "msc", "littlefs")


def _device_chip_family(device: dict[str, Any], esptool_chip: str | None) -> tuple[str, str]:
    """(family, where it came from) for *device*; ``("", "")`` when unknown."""
    from hil_controller.adapters.board_identity import normalize_chip

    family = normalize_chip(device.get("chip"))
    if family:
        return family, "the device record's chip"
    family = normalize_chip(esptool_chip)
    if family:
        return family, "params.esptool_chip"
    model = str(device.get("model") or "")
    if "huzzah32" in re.sub(r"[^0-9a-z]", "", model.lower()):
        return "esp32", f"model {model!r}"
    m = _MODEL_CHIP_RE.search(model)
    if m:
        return normalize_chip(m.group(0)) or "", f"model {model!r}"
    return "", ""


def ws_secrets_storage(
    device: dict[str, Any] | None, esptool_chip: str | None = None
) -> tuple[str, str]:
    """Where a WipperSnapper Arduino build on *device* reads secrets.json.

    Returns ``("littlefs" | "msc", reason)``. The record's ``chip`` (read from
    the board) decides when set; else the WS LittleFS boards table; else the
    chip family from ``esptool_chip`` or the ESP32 part named in ``model``.
    LittleFS for a family with no USB-OTG
    (classic ESP32 incl. PICO / Huzzah32 / Feather V2, C2 / C3 / C5 / C6 / H2).
    Anything else (S2 / S3 / P4 native USB, SAMD, RP2040, non-esptool
    flashers, unknown) keeps the USB drive.
    """
    device = device or {}
    flasher = str(device.get("flasher") or "").strip().lower()
    if flasher not in ("", "esptool"):
        return "msc", f"flasher {flasher} (not an esptool board)"
    family, where = _device_chip_family(device, esptool_chip)
    if not device.get("chip"):
        # No chip read from the board itself: a WS board name in the record wins
        # over esptool_chip / model text.
        part = board_fs_partition(device)
        if part is not None:
            return "littlefs", part.source
    if family in NO_USB_DRIVE_FAMILIES:
        return "littlefs", f"{family} (from {where}) has no USB-OTG, so no USB drive"
    return "msc", f"{family} (from {where})" if family else "chip family unknown"


#: write_secrets_msc keys that only mean something for the USB drive.
_MSC_ONLY_KEYS = ("msc_filter", "attempts", "settle_s", "filename")
#: Keys a secrets stage carries over to its LittleFS form.
_SECRETS_KEYS = ("io_url", "io_port", "secrets_extra")


def apply_secrets_storage(
    stages: list[dict[str, Any]],
    device: dict[str, Any] | None,
    *,
    mode: Any = "auto",
    esptool_chip: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Point a stage list's ``write_secrets_msc`` at LittleFS when the board needs it.

    ``mode`` is the job's ``params.secrets_storage``: ``auto`` (default, see
    :func:`ws_secrets_storage`), ``msc`` (leave the stages alone) or
    ``littlefs`` (always convert). Each top-level ``write_secrets_msc``
    becomes:

    * ``littlefs_secrets: true`` on the last esptool ``flash`` of the job's own
      firmware before it (firmware + secrets image in one ``write_flash``), the
      secrets stage dropped, and a ``power_cycle`` left doubled by the drop
      (identical to the one before it) dropped too; or
    * with no such flash, a ``write_secrets_littlefs`` stage in its place.

    ``io_url`` / ``io_port`` / ``secrets_extra`` go with it. Returns the new
    list (copies) and notes to log. Raises ``ValueError`` for a bad mode.
    """
    if mode is None or mode == "":
        mode = "auto"
    mode = str(mode).strip().lower()
    if mode not in SECRETS_STORAGE_MODES:
        raise ValueError(
            f"secrets_storage must be one of {', '.join(SECRETS_STORAGE_MODES)} (got {mode!r})"
        )
    if mode == "msc" or not any(s.get("type") == "write_secrets_msc" for s in stages):
        return stages, []
    if mode == "auto":
        storage, why = ws_secrets_storage(device, esptool_chip)
        if storage != "littlefs":
            return stages, []
    else:
        why = "params.secrets_storage: littlefs"
    out: list[dict[str, Any] | None] = [dict(s) for s in stages]
    notes: list[str] = []
    for i, stage in enumerate(out):
        if stage is None or stage.get("type") != "write_secrets_msc":
            continue
        carry = {k: stage[k] for k in _SECRETS_KEYS if k in stage}
        flash_at = next(
            (
                j
                for j in range(i - 1, -1, -1)
                if (s := out[j]) is not None
                and s.get("type") == "flash"
                and s.get("flasher") in (None, "", "esptool")
                and not s.get("path")
                and not s.get("littlefs_secrets")
            ),
            None,
        )
        if flash_at is not None:
            target = out[flash_at]
            assert target is not None
            out[flash_at] = {**target, "littlefs_secrets": True, **carry}
            out[i] = None
            prev = next((s for s in reversed(out[:i]) if s is not None), None)
            nxt_i = next((k for k in range(i + 1, len(out)) if out[k] is not None), None)
            if (
                nxt_i is not None
                and prev is not None
                and prev.get("type") == "power_cycle"
                and out[nxt_i] == prev
            ):
                out[nxt_i] = None
            notes.append(
                f"secrets.json -> LittleFS ({why}): merged into flash stage {flash_at + 1} "
                "(firmware + secrets image in one write_flash) instead of write_secrets_msc"
            )
        else:
            rest = {
                k: v for k, v in stage.items() if k != "type" and k not in _MSC_ONLY_KEYS
            }
            out[i] = {"type": "write_secrets_littlefs", **rest}
            notes.append(
                f"secrets.json -> LittleFS ({why}): write_secrets_msc runs as "
                "write_secrets_littlefs (its own esptool session)"
            )
    return [s for s in out if s is not None], notes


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

    Offline helper (tests, building a single provisioning image). The bench
    writes firmware and secrets as two segments of one ``write_flash`` instead
    (``bench_stages._littlefs_flash_segments``), so nothing is padded on the
    wire. A firmware shorter than the filesystem offset is padded with 0xFF
    (erased flash); one that already reaches into the filesystem region has
    that region replaced.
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
    """``littlefs-python``, imported only when an image is built or read.

    It is the optional ``littlefs`` extra (``pip install -e '.[littlefs]'``): a
    controller without it runs every job except a LittleFS secrets write.
    """
    try:
        import littlefs
    except ImportError as exc:
        raise LittlefsSecretsError(
            "the littlefs-python package is not installed on the controller: "
            "pip install -e '.[littlefs]' (or pip install littlefs-python)"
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
