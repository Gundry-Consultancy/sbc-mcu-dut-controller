"""Read-only "identify device": chip type + factory MAC of the board at a port.

For surveys (``POST /v1/devices/{id}/identify``, MCP ``identify_device``): what
is physically on a device record's port, without flashing anything. The
result is compared with the record (:func:`board_identity.compare_observed`)
and carries the ``PATCH`` body that would record it.

How the board is read, by what the host's sysfs shows at ``hub_port_path``:

* Espressif USB-Serial/JTAG (``303a:1001``, S3 / C3 / C5 / C6 / H2 running any
  firmware, or in its ROM): its USB iSerial *is* the factory MAC, so no esptool
  session and no reset. ``esptool: "always"`` adds an esptool read for the chip.
* Espressif ROM download over USB-OTG (``303a:0002``, an S2 / S3 already in
  download mode): refused. The OTG ROM drops off USB when any esptool session
  ends, ``--no-stub --after no_reset`` included (job 4d1ffabb, 2026-12-09: the
  read succeeded, then the Metro S2 never re-enumerated). A firmware-bench job
  checks such a board from its ``wipper_boot_out.txt`` or its write session.
* UART bridge (CP210x / CH34x / FTDI): esptool ``read_mac`` with its default
  reset. This **resets the running app** (DTR/RTS into the ROM, ``hard_reset``
  back out); nothing is written.
* USB mode unknown (no ``hub_port_path`` on record, nothing at it, or sysfs
  unreadable over SSH): refused. It could be a native-USB board, where
  esptool's DTR/RTS reset reboots a TinyUSB app into its ROM.
* Anything else (a native-USB S2 / S3 running TinyUSB firmware, TinyUF2):
  refused. esptool needs a 1200-baud touch there, and an S2 touched into its
  ROM can stay there after the watchdog reset. Identify it inside a job (the
  firmware-bench identity check reads it once the job has it in download mode).

esptool runs on the host that owns the port (the device's ``hub_host_id``,
else its ``host_id``: :func:`hil_controller.hosts.registry.dut_host_id`, as
firmware-bench) with the job-style ``sudo`` flag, always at 115200.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from hil_controller.adapters.board_identity import (
    IdentityCheck,
    compare_observed,
    normalize_mac,
    parse_base_mac,
    parse_chip,
)
from hil_controller.adapters.flashers.base import FlasherError
from hil_controller.adapters.flashers.esptool import EsptoolFlasher

ESPRESSIF_VID = "303a"
USB_JTAG_PID = "1001"
ROM_OTG_PID = "0002"
UART_BRIDGE_VIDS = frozenset({"10c4", "1a86", "0403"})
ESPTOOL_MODES = ("auto", "always", "never")


#: Baud of every identity read. esptool sends the ROM a ``CHANGE_BAUDRATE``
#: only when ``--baud`` is above 115200, and with ``--no-stub --after no_reset``
#: nothing resets the ROM afterwards: a read at the job's flash baud (921600)
#: would leave a UART-bridge chip's ROM at 921600 for the next ``--before
#: no_reset`` session, which opens at 115200 and gets no answer.
IDENTITY_BAUD = 115200


async def read_identity_text(
    flasher: EsptoolFlasher, *, before: str | None, after: str = "no_reset"
) -> str:
    """One esptool ``read_mac`` session; returns its output (chip + MAC lines).

    ``--no-stub``: the ROM loader answers ``read_mac`` itself, so no stub is
    uploaded and none has to exit afterwards. With ``after`` ``no_reset`` the
    chip stays in the loader for whatever comes next on USB-Serial/JTAG and
    UART-bridge boards. NOT on a USB-OTG ROM (``303a:0002``, every native-USB
    ESP32-S2): it drops off USB when the session ends even so (job 4d1ffabb),
    so callers must not run this there (``bench_stages._identity_session_unsafe``).
    Always at :data:`IDENTITY_BAUD`, whatever *flasher*'s own baud (which the
    job's later sessions keep using). Raises :class:`FlasherError` when esptool
    fails.
    """
    argv = flasher._base_argv(before=before, after=after)
    i = argv.index("--baud")
    argv[i + 1] = str(IDENTITY_BAUD)
    if "--no-stub" not in argv:
        argv.append("--no-stub")
    argv.append("read_mac")
    result = await flasher._run_esptool(argv)
    return (result.stdout or "") + "\n" + (result.stderr or "")


class IdentifyRefused(RuntimeError):
    """Identifying this board would need a step that is not read-only."""


def _valid_busid(busid: Any) -> bool:
    return bool(busid) and not str(busid).startswith("/") and bool(
        re.fullmatch(r"[\d.\-:]+", str(busid))
    )


def _sysfs_script(busid: str) -> str:
    d = f"/sys/bus/usb/devices/{busid}"
    return (
        f"if [ -e {d}/idVendor ]; then echo vid=$(cat {d}/idVendor) pid=$(cat {d}/idProduct) "
        f"serial=$(cat {d}/serial 2>/dev/null); else echo absent; fi"
    )


async def read_usb(transport: Any, busid: str | None) -> dict[str, str] | None:
    """``{vid, pid, serial}`` of the USB device at *busid* (None = unknown / absent)."""
    if not _valid_busid(busid):
        return None
    try:
        res = await asyncio.wait_for(
            transport.exec(["bash", "-lc", _sysfs_script(str(busid))]), timeout=10
        )
    except Exception:  # noqa: BLE001 — unreadable sysfs is "unknown"
        return None
    out = getattr(res, "stdout", "") or ""
    m = re.search(r"vid=(\w+)\s+pid=(\w+)\s+serial=(\S*)", out)
    if not m:
        return None
    return {"vid": m.group(1).lower(), "pid": m.group(2).lower(), "serial": m.group(3)}


async def identify_device(
    transport: Any,
    device: dict[str, Any],
    *,
    esptool: str = "auto",
    sudo: bool = False,
) -> dict[str, Any]:
    """Read chip + MAC of the board on *device*'s port, read-only; compare with the record.

    *transport* is the host that owns the port. Raises :class:`IdentifyRefused`
    when that is not possible without a bootloader touch (or the USB mode is
    unknown), :class:`FlasherError` when esptool cannot connect, and
    ``ValueError`` when the record's ``mac`` is not a MAC address.
    """
    if esptool not in ESPTOOL_MODES:
        raise ValueError(f"esptool must be one of {ESPTOOL_MODES}")
    device_id = str(device.get("id") or "")
    port = str(device.get("serial_port") or "")
    busid = device.get("hub_port_path")
    usb = await read_usb(transport, busid)
    if usb is None:
        cause = (
            f"the device record has no usable hub_port_path ({busid!r})"
            if not _valid_busid(busid)
            else f"sysfs at {busid} shows no USB device (or could not be read on its host)"
        )
        raise IdentifyRefused(
            f"USB mode of {device_id or port} is unknown: {cause}. A native-USB board would "
            "be rebooted by esptool's reset, so nothing was run. Set hub_port_path, check "
            "the board is plugged in, or identify it from a firmware-bench job"
        )
    vid, pid = (usb or {}).get("vid", ""), (usb or {}).get("pid", "")
    observed_mac: str | None = None
    observed_chip: str | None = None
    method = ""
    raw = ""

    if vid == ESPRESSIF_VID and pid == USB_JTAG_PID:
        try:
            observed_mac = normalize_mac((usb or {}).get("serial"))
            method = "usb-serial-jtag iSerial (no esptool, no reset)"
        except ValueError:
            observed_mac = None
    before: str | None
    after: str | None
    if vid == ESPRESSIF_VID and pid == ROM_OTG_PID:
        raise IdentifyRefused(
            f"the board at {busid} is in the USB-OTG ROM ({vid}:{pid}): it drops off USB "
            "when an esptool session ends, even a --no-stub --after no_reset read_mac, "
            "and then needs BOOT+RESET by hand. Nothing was run. Identify it from a "
            "firmware-bench job (it checks the MAC from wipper_boot_out.txt or the write "
            "session's own output)"
        )
    if vid == ESPRESSIF_VID and pid == USB_JTAG_PID:
        before, after = None, "hard_reset"
    elif vid in UART_BRIDGE_VIDS:
        before, after = None, "hard_reset"
    else:
        before = after = None
    run_esptool = esptool == "always" or (esptool == "auto" and observed_mac is None)
    if run_esptool:
        if not port:
            raise IdentifyRefused(f"device {device_id} has no serial_port to run esptool on")
        if after is None:
            raise IdentifyRefused(
                f"the board at {busid} is {vid}:{pid}, a native-USB app (or TinyUF2): esptool "
                "would need a 1200-baud touch into the ROM, which is not read-only. "
                "Identify it from a firmware-bench job (its identity check reads the MAC "
                "during the job)"
            )
        flasher = EsptoolFlasher(
            transport=transport, port=port, chip="auto", baud=IDENTITY_BAUD, sudo=sudo,
            connect_retries=1, cli="auto",
        )
        raw = await read_identity_text(flasher, before=before, after=after)
        observed_mac = parse_base_mac(raw) or observed_mac
        observed_chip = parse_chip(raw)
        method = (
            f"esptool read_mac (--before {before or 'default_reset'} --after {after}"
            + (", resets the running app" if after == "hard_reset" else "")
            + ")"
        )
    elif esptool == "never" and observed_mac is None:
        raise IdentifyRefused(
            f"the board at {busid or port} has no MAC in its USB iSerial; "
            "identifying it needs esptool (esptool: auto)"
        )

    check: IdentityCheck = compare_observed(
        port=port or str(busid or ""),
        observed_mac=observed_mac,
        observed_chip=observed_chip,
        expected_mac=device.get("mac"),
        expected_chip=device.get("chip"),
    )
    out = check.as_dict(device_id)
    out["method"] = method
    out["usb"] = usb
    if raw:
        out["esptool_output"] = raw[-4000:]
    return out


__all__ = [
    "ESPTOOL_MODES",
    "IDENTITY_BAUD",
    "FlasherError",
    "IdentifyRefused",
    "identify_device",
    "read_identity_text",
    "read_usb",
]
