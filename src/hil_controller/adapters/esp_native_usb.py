"""Native-USB ESP32-S2 / ESP32-S3 flashing: bootloader entry, mode detection, host-local port.

Why this exists (smoke test 2026-12-09, Metro ESP32-S2 on rpi-hil003): the
generic ESP32 cycle (``enter_bootloader`` probe, then separate ``erase`` /
``flash`` / ``verify`` esptool runs with ``--before no_reset``) cannot work on an
ESP32-S2. Its ROM download mode runs over **USB-OTG**: each esptool session loads
the flasher stub, and ``--after no_reset`` then exits the stub back to the ROM,
which re-enumerates USB and drops download mode, so the next session finds the
app again ("No serial data received"). A ``default_reset`` after the erase is
worse: the blank S2 resets with GPIO0 high, has no app to start USB, and leaves
the bus until someone holds BOOT and presses RESET.

The native-USB cycle here:

1. **Entry by 1200-baud touch** when firmware is running: open the CDC port at
   1200 baud and close it (``stty`` drops DTR on close), then watch the USB
   device at the DUT's ``hub_port_path`` in sysfs, with no esptool session, to
   see where the board landed: ROM download (Espressif ``303a:0002``), TinyUF2
   (vendor VID, mass storage, no CDC), USB-Serial/JTAG (``303a:1001``, S3/C3),
   still the app, or gone. A board the Pi cannot see at all is blank or dead:
   the job fails with "needs manual BOOT+RESET" (or uses a mapped BOOT strap).
2. **Flash** with ``--before no_reset`` on every esptool step and
   ``--after watchdog_reset`` only on the LAST one, which reboots the chip into
   the new firmware. On an S2 the whole flash is ONE session
   (``write_flash --erase-all`` + esptool's built-in hash check), so download
   mode never has to survive a reconnect. S3 boards keep the proven multi-step
   chain (its ROM uses USB-Serial/JTAG, which survives reconnects).
3. **Host-local**: esptool runs on the bench host that physically holds the
   DUT (the SSH transport), by ``/dev/serial/by-path`` or, before the tty node
   exists, by the tty under the USB location in sysfs. Never through a USB/IP
   attachment to the controller, which breaks while the board re-enumerates.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

#: Espressif's own USB VID: ROM download over USB-OTG (``0002``) and the
#: built-in USB-Serial/JTAG peripheral (``1001``).
ESPRESSIF_VID = "303a"
ROM_OTG_PIDS = frozenset({"0002"})
USB_JTAG_PIDS = frozenset({"1001"})
#: UART bridge VIDs (CP210x, CH34x/CH9102, FTDI): such a board is not native USB.
UART_BRIDGE_VIDS = frozenset({"10c4", "1a86", "0403"})

#: USB interface classes in sysfs ``bInterfaceClass``.
_CDC_CLASSES = frozenset({"02", "0a"})
_MSC_CLASS = "08"

#: Families handled here, and their app (bootloader) offset in a merged image.
NATIVE_USB_FAMILIES = ("esp32s2", "esp32s3")


def native_usb_family(device: dict[str, Any] | None, chip: str | None = None) -> str | None:
    """``"esp32s2"`` / ``"esp32s3"`` for a native-USB board, else None.

    Checks an explicit esptool ``chip`` (not ``auto``), then the device's
    ``build_target``, ``model`` and ``id`` (case, ``-``, ``_`` and spaces
    ignored, so "Metro ESP32-S2", ``metroesp32s2`` and ``qtpy_esp32s3`` all
    match). A board whose USB VID is a UART bridge (CP210x / CH34x / FTDI) is
    not native USB, whatever its chip.
    """
    device = device or {}
    usb = device.get("usb") or {}
    if isinstance(usb, dict) and str(usb.get("vid") or "").lower() in UART_BRIDGE_VIDS:
        return None
    texts = []
    if chip and str(chip).lower() != "auto":
        texts.append(str(chip))
    texts += [str(device.get(k) or "") for k in ("build_target", "model", "id")]
    for text in texts:
        norm = re.sub(r"[\s_\-]", "", text.lower())
        for family in NATIVE_USB_FAMILIES:
            if family in norm:
                return family
    return None


@dataclass
class UsbMode:
    """What the host sees at a USB location (``kind`` is one of the constants)."""

    kind: str
    vid: str = ""
    pid: str = ""
    classes: list[str] = field(default_factory=list)

    def label(self) -> str:
        ids = f" {self.vid}:{self.pid}" if self.vid else ""
        return f"{self.kind}{ids}"


ABSENT = "absent"  # nothing enumerated at the busid
ROM = "rom"  # Espressif ROM download over USB-OTG (303a:0002): esptool-ready
USB_JTAG = "usb_jtag"  # Espressif USB-Serial/JTAG (303a:1001): ROM or HWCDC app
UF2 = "uf2"  # mass storage, no CDC: TinyUF2 bootloader
APP = "app"  # anything with a CDC interface: a running app
UNKNOWN = "unknown"  # no busid, or sysfs unreadable


def classify_usb(vid: str, pid: str, classes: list[str]) -> str:
    vid, pid = vid.lower().strip(), pid.lower().strip()
    if not vid:
        return ABSENT
    if vid == ESPRESSIF_VID and pid in ROM_OTG_PIDS:
        return ROM
    if vid == ESPRESSIF_VID and pid in USB_JTAG_PIDS:
        return USB_JTAG
    has_cdc = any(c.lower() in _CDC_CLASSES for c in classes)
    if not has_cdc and _MSC_CLASS in classes:
        return UF2
    return APP


def _usb_mode_script(busid: str) -> str:
    d = f"/sys/bus/usb/devices/{busid}"
    return (
        f"if [ -e {d}/idVendor ]; then echo vid=$(cat {d}/idVendor) pid=$(cat {d}/idProduct); "
        f"cat {d}/{busid}:*/bInterfaceClass 2>/dev/null | sed 's/^/class=/'; "
        "else echo absent; fi"
    )


async def usb_mode(transport: Any, busid: str | None) -> UsbMode:
    """Read the USB device at *busid* from the host's sysfs (no esptool, no port open)."""
    if not busid or str(busid).startswith("/"):
        return UsbMode(UNKNOWN)
    try:
        res = await asyncio.wait_for(
            transport.exec(["bash", "-lc", _usb_mode_script(str(busid))]), timeout=10
        )
    except Exception:  # noqa: BLE001 — unreadable is unknown, never "absent"
        return UsbMode(UNKNOWN)
    if getattr(res, "exit_status", 1) != 0:
        return UsbMode(UNKNOWN)
    out = getattr(res, "stdout", "") or ""
    if out.strip() == "absent":
        return UsbMode(ABSENT)
    m = re.search(r"vid=(\w+)\s+pid=(\w+)", out)
    if not m:
        return UsbMode(UNKNOWN)
    classes = re.findall(r"class=(\w+)", out)
    vid, pid = m.group(1), m.group(2)
    return UsbMode(classify_usb(vid, pid, classes), vid.lower(), pid.lower(), classes)


async def resolve_host_port(transport: Any, *, port: str, busid: str | None) -> str:
    """The port esptool should open on the DUT's own host.

    ``port`` (normally ``/dev/serial/by-path/...``, which stays the same across
    app / ROM since it names the USB location) wins when it exists. Before udev
    has made that link (or with no ``serial_port`` set), the tty is found under
    the USB location in sysfs (``<busid>:1.*/tty/ttyACM*``). Falls back to
    ``port`` unchanged.
    """
    if port:
        try:
            res = await transport.exec(["test", "-e", port])
            if getattr(res, "exit_status", 1) == 0:
                return port
        except Exception:  # noqa: BLE001
            pass
    if busid and not str(busid).startswith("/"):
        try:
            res = await transport.exec(
                ["bash", "-lc", f"ls -d /sys/bus/usb/devices/{busid}:1.*/tty/tty* 2>/dev/null"]
            )
            ttys = [ln.rsplit("/", 1)[-1] for ln in (res.stdout or "").split() if ln.strip()]
            if ttys:
                return f"/dev/{sorted(ttys)[0]}"
        except Exception:  # noqa: BLE001
            pass
    return port


class NativeUsbEntryError(RuntimeError):
    """The native-USB board could not be put in ROM download mode (``needs`` says why)."""

    def __init__(self, msg: str, *, mode: UsbMode, blank: bool = False) -> None:
        super().__init__(msg)
        self.mode = mode
        self.blank = blank


BLANK_MSG = (
    "the bench host sees no USB device at {busid}: the board is blank (erased, no app) or "
    "unpowered. A 1200-baud touch cannot work without a running app, and a native-USB "
    "ESP32-S2/S3 ROM only enumerates when BOOT (GPIO0) is held during RESET: needs manual "
    "BOOT+RESET (or map a BOOT strap: devices.bootsel_channel), then re-run. Not a host "
    "USB wedge (infra error, not a test verdict)"
)


async def enter_rom_download(
    transport: Any,
    *,
    port: str,
    busid: str | None,
    touch: Callable[[str], Awaitable[None]],
    strap: Callable[[], Awaitable[None]] | None = None,
    attempts: int = 4,
    touch_settle_s: float = 8.0,
    poll_s: float = 0.5,
    on_line: Callable[[str], None] | None = None,
) -> tuple[UsbMode, str]:
    """Get a native-USB ESP32-S2/S3 into ROM download mode without an esptool session.

    Returns ``(mode, port)``: ``mode.kind`` is :data:`ROM` (USB-OTG download,
    esptool-ready) or :data:`USB_JTAG` (an S3's Serial/JTAG: esptool's own
    probe/reset ladder takes over), and ``port`` is the host-local tty to use.
    :data:`UNKNOWN` (no busid) is returned unchanged for the caller's fallback.

    - ROM / USB-JTAG already: done, nothing touched.
    - Running app: up to ``attempts`` 1200-baud touches (``touch(port)``), each
      followed by up to ``touch_settle_s`` of sysfs polling for the board to
      come back as ROM / TinyUF2 / still-app.
    - TinyUF2 (mass storage, no CDC): no second touch is possible (TinyUF2 has
      no CDC port on ESP32-S2/S3) and esptool cannot talk to it. With a BOOT
      strap (``strap``) the board is cold-booted with BOOT held; otherwise
      :class:`NativeUsbEntryError` says to flash a ``.uf2`` (``flasher:
      uf2-msc``) or map a strap.
    - Nothing at the busid (blank / unpowered): ``strap`` if mapped, else
      :class:`NativeUsbEntryError` with ``blank=True`` ("needs manual
      BOOT+RESET"). Never a host-wedge signal.
    """

    def log(msg: str) -> None:
        if on_line is not None:
            try:
                on_line(msg)
            except Exception:  # noqa: BLE001
                pass

    async def ready(mode: UsbMode) -> tuple[UsbMode, str]:
        here = await resolve_host_port(transport, port=port, busid=busid)
        log(f"native-USB entry: {mode.label()} at {busid}; esptool runs host-local on {here}")
        return mode, here

    async def via_strap(why: str, mode: UsbMode) -> tuple[UsbMode, str]:
        if strap is None:
            if mode.kind == ABSENT:
                raise NativeUsbEntryError(BLANK_MSG.format(busid=busid), mode=mode, blank=True)
            raise NativeUsbEntryError(
                f"board at {busid} landed in TinyUF2 ({mode.label()}: mass storage, no CDC) "
                "after the 1200-baud touch. TinyUF2 has no CDC port for a second touch and "
                "esptool cannot talk to it: flash a .uf2 with flasher uf2-msc, or map a BOOT "
                "strap (devices.bootsel_channel) so the board can be cold-booted into the ROM "
                "(infra error, not a test verdict)",
                mode=mode,
            )
        log(f"native-USB entry: {why}; cold-boot with the BOOT strap held")
        await strap()
        landed = await _await_mode(
            transport, busid, {ROM, USB_JTAG}, timeout_s=touch_settle_s, poll_s=poll_s
        )
        if landed.kind in (ROM, USB_JTAG):
            return await ready(landed)
        if landed.kind == ABSENT:
            raise NativeUsbEntryError(BLANK_MSG.format(busid=busid), mode=landed, blank=True)
        raise NativeUsbEntryError(
            f"BOOT-strap cold boot left the board at {busid} as {landed.label()}, not the ROM "
            "(infra error, not a test verdict)",
            mode=landed,
        )

    mode = await usb_mode(transport, busid)
    log(f"native-USB entry: host sees {mode.label()} at {busid or '(no hub_port_path)'}")
    if mode.kind in (ROM, USB_JTAG, UNKNOWN):
        return (await ready(mode)) if mode.kind != UNKNOWN else (mode, port)
    if mode.kind == ABSENT:
        return await via_strap("nothing enumerated (blank or unpowered)", mode)
    if mode.kind == UF2:
        return await via_strap("board is in TinyUF2", mode)

    for i in range(max(1, attempts)):
        here = await resolve_host_port(transport, port=port, busid=busid)
        log(f"native-USB entry: 1200-baud touch {i + 1}/{attempts} on {here}")
        await touch(here)
        mode = await _await_mode(
            transport, busid, {ROM, USB_JTAG, UF2}, timeout_s=touch_settle_s, poll_s=poll_s
        )
        log(f"native-USB entry: after touch {i + 1}: {mode.label()}")
        if mode.kind in (ROM, USB_JTAG):
            return await ready(mode)
        if mode.kind == UF2:
            return await via_strap("the touch landed in TinyUF2", mode)
    if mode.kind == ABSENT:
        return await via_strap("board left USB after the touch and did not come back", mode)
    raise NativeUsbEntryError(
        f"board at {busid} is still {mode.label()} after {attempts} 1200-baud touches: the "
        "running firmware does not honour the touch (infra error, not a test verdict)",
        mode=mode,
    )


async def _await_mode(
    transport: Any, busid: str | None, want: set[str], *, timeout_s: float, poll_s: float
) -> UsbMode:
    """Poll sysfs until the device at *busid* is one of *want* (or the window ends)."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    mode = await usb_mode(transport, busid)
    while mode.kind not in want and time.monotonic() < deadline:
        await asyncio.sleep(poll_s)
        mode = await usb_mode(transport, busid)
    return mode


#: Default firmware-bench cycle for a native-USB **ESP32-S2** (USB-OTG ROM):
#: 1200-baud touch entry (sysfs mode check, no esptool probe), then ONE esptool
#: session that erases, writes, hash-verifies and watchdog-resets into the app.
ESP32S2_NATIVE_USB_FLASH_STAGES: list[dict[str, Any]] = [
    {"type": "enter_bootloader", "entry": "native_usb"},
    {
        "type": "flash",
        "offset": "0x0",
        "erase_all": True,
        "before": "no_reset",
        "after": "watchdog_reset",
    },
    {"type": "power_cycle"},
]

#: Default cycle for a native-USB **ESP32-S3** (ROM over USB-Serial/JTAG): the
#: proven no-reset erase -> flash -> verify chain, ending with ONE watchdog reset
#: on the last esptool step.
ESP32S3_NATIVE_USB_FLASH_STAGES: list[dict[str, Any]] = [
    {"type": "enter_bootloader", "entry": "native_usb"},
    {"type": "erase", "before": "no_reset", "after": "no_reset"},
    {"type": "flash", "offset": "0x0", "before": "no_reset", "after": "no_reset"},
    {"type": "verify", "before": "no_reset", "after": "watchdog_reset"},
    {"type": "power_cycle"},
]


def native_usb_flash_stages(family: str) -> list[dict[str, Any]]:
    chosen = (
        ESP32S2_NATIVE_USB_FLASH_STAGES if family == "esp32s2" else ESP32S3_NATIVE_USB_FLASH_STAGES
    )
    return [dict(s) for s in chosen]


_RESETTING_BEFORE = ("default_reset", "usb_reset")
_ESPTOOL_STAGES = ("erase", "flash", "verify", "esptool_rescue")


def check_no_reset_after_erase(stages: list[dict[str, Any]], family: str | None) -> None:
    """Refuse a pipeline that resets a native-USB chip after erasing it.

    On a native-USB ESP32-S2/S3, ``--before default_reset`` / ``usb_reset``
    after an erase reboots a blank chip with GPIO0 high: no app, so no USB, and
    the board needs a manual BOOT+RESET (smoke 2026-12-09). Raises ValueError
    naming the stage; ``allow_reset_after_erase: true`` on that stage opts out.
    """
    if family not in NATIVE_USB_FAMILIES:
        return
    erased = False
    for i, st in enumerate(stages):
        stype = st.get("type")
        flasher = str(st.get("flasher") or "esptool")
        if stype not in _ESPTOOL_STAGES or flasher != "esptool":
            continue
        before = st.get("before")
        if erased and before in _RESETTING_BEFORE and not st.get("allow_reset_after_erase"):
            raise ValueError(
                f"stage {i} ({stype}): --before {before} after an erase on a native-USB "
                f"{family} would reset a blank chip off USB (needs manual BOOT+RESET). Use "
                "before: no_reset (end the flash with after: watchdog_reset), or set "
                "allow_reset_after_erase: true on the stage"
            )
        if stype == "erase" or st.get("erase_all") or (
            stype == "esptool_rescue" and st.get("action") == "erase_flash"
        ):
            erased = True
