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

from hil_controller.power_learning import learned_ineffective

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
        # "esp32s3" but not "esp32s31" (the S31 bridge) or any longer chip name.
        m = _FAMILY_RE.search(norm)
        if m:
            return m.group(1)
    return None


_FAMILY_RE = re.compile(r"(esp32s[23])(?!\d)")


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
    absent_grace_s: float = 15.0,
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
    - Nothing at the busid: sysfs is polled for up to ``absent_grace_s``
      (default 15 s) first, because a board right after a power-cycle, or an
      app in the middle of its own reboot, is briefly absent too. Still nothing
      (blank / unpowered): ``strap`` if mapped, else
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

    async def grace(mode: UsbMode, why: str) -> UsbMode:
        if mode.kind != ABSENT or absent_grace_s <= 0:
            return mode
        log(f"native-USB entry: nothing at {busid} ({why}); waiting up to "
            f"{absent_grace_s:g}s for it to enumerate before calling it blank")
        mode = await _await_mode(
            transport, busid, _PRESENT_KINDS, timeout_s=absent_grace_s, poll_s=poll_s
        )
        log(f"native-USB entry: after the wait: {mode.label()}")
        return mode

    mode = await usb_mode(transport, busid)
    log(f"native-USB entry: host sees {mode.label()} at {busid or '(no hub_port_path)'}")
    mode = await grace(mode, "first look")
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
    mode = await grace(mode, "after the touches")
    if mode.kind in (ROM, USB_JTAG):
        return await ready(mode)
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
    """Poll sysfs until the device at *busid* is one of *want* (or the window ends).

    The window is counted in polls (``timeout_s / poll_s``), so each SSH round
    trip only lengthens it, never shortens it.
    """
    polls = int(max(0.0, timeout_s) / poll_s) if poll_s > 0 else 0
    mode = await usb_mode(transport, busid)
    n = 0
    while mode.kind not in want and n < polls:
        await asyncio.sleep(poll_s)
        mode = await usb_mode(transport, busid)
        n += 1
    return mode


#: Everything but ABSENT: "something enumerated at the busid".
_PRESENT_KINDS = {ROM, USB_JTAG, UF2, APP, UNKNOWN}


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


#: ``--before`` values that reset the chip. ``None`` (omitted) is esptool's
#: default, ``default_reset``, so it resets too.
_RESETTING_BEFORE = (None, "default_reset", "usb_reset")
#: Explicit ``--after`` values that reset the chip. An omitted ``after`` on an
#: erase is NOT refused: operator rescue routes send ``erase_flash`` with
#: esptool's own default on purpose.
_RESETTING_AFTER = ("hard_reset", "watchdog_reset", "soft_reset")
_ESPTOOL_STAGES = ("erase", "flash", "verify", "esptool_rescue")


def _reset_mode(value: Any) -> str | None:
    return None if value is None else str(value).strip().lower().replace("-", "_")


def _is_esptool(stage: dict[str, Any]) -> bool:
    return stage.get("type") in _ESPTOOL_STAGES and str(stage.get("flasher") or "esptool") == (
        "esptool"
    )


def _is_erase(stage: dict[str, Any]) -> bool:
    """A separate erase session (NOT a write with ``erase_all``)."""
    return stage.get("type") == "erase" or (
        stage.get("type") == "esptool_rescue" and stage.get("action") == "erase_flash"
    )


def fold_s2_erase_into_flash(
    stages: list[dict[str, Any]], family: str | None
) -> tuple[list[dict[str, Any]], list[str]]:
    """Rewrite an ESP32-S2 pipeline so the chip is never left blank between sessions.

    On a native-USB ESP32-S2 every esptool session that ends exits the stub and
    drops ROM download mode, so a standalone ``erase`` session followed by a
    ``flash`` session erases the chip and then cannot reach it: the board
    reboots blank and leaves USB (manual BOOT+RESET each time). CI callers send
    exactly that (``enter_bootloader`` / ``erase`` / ``flash`` [/ ``verify``]).

    For ``family == "esp32s2"``:

    * an esptool ``erase`` stage immediately followed (among esptool stages) by
      an esptool ``flash`` is folded into that flash: ``erase_all: true``,
      ``before: no_reset``, ``after: watchdog_reset`` (one ``write_flash
      --erase-all`` session, hash-verified by esptool);
    * a ``verify`` right after such a flash is dropped: the write is already
      hash-verified, and a second session cannot reach the ROM after the
      watchdog reset;
    * an ``erase`` with no following esptool ``flash`` raises ValueError: it
      would leave the board blank and off USB.

    Other families, and stages that set ``allow_reset_after_erase: true``, are
    returned unchanged. Returns ``(stages, notes)``; the input is not mutated.
    """
    if family != "esp32s2":
        return [dict(s) for s in stages], []
    out: list[dict[str, Any]] = []
    notes: list[str] = []
    i = 0
    src = [dict(s) for s in stages]
    while i < len(src):
        st = src[i]
        if st.get("type") == "erase" and _is_esptool(st) and not st.get("allow_reset_after_erase"):
            j = next((k for k in range(i + 1, len(src)) if _is_esptool(src[k])), None)
            if j is None or src[j].get("type") != "flash":
                nxt = src[j].get("type") if j is not None else "nothing"
                raise ValueError(
                    f"stage {i} (erase): a separate erase session on a native-USB ESP32-S2 "
                    f"is followed by {nxt}, not a flash. The erase would leave the chip blank "
                    "and the session's end drops download mode, so it leaves USB (needs "
                    "manual BOOT+RESET). Drop the erase stage: the S2 flash erases in the same "
                    "session (erase_all)"
                )
            flash = {
                **src[j],
                "erase_all": True,
                "before": "no_reset",
                "after": "watchdog_reset",
            }
            out.extend(src[i + 1 : j])  # any non-esptool stages in between keep their place
            out.append(flash)
            notes.append(
                f"esp32s2: folded erase (stage {i}) into flash (stage {j}): one write_flash "
                "--erase-all session, --before no_reset --after watchdog_reset"
            )
            k = next((k for k in range(j + 1, len(src)) if _is_esptool(src[k])), None)
            if k is not None and src[k].get("type") == "verify":
                out.extend(src[j + 1 : k])
                notes.append(
                    f"esp32s2: dropped verify (stage {k}): write_flash already hash-verifies, "
                    "and a second session cannot reach the ROM after the watchdog reset"
                )
                i = k + 1
            else:
                i = j + 1
            continue
        out.append(st)
        i += 1
    return out, notes


def check_no_reset_after_erase(stages: list[dict[str, Any]], family: str | None) -> None:
    """Refuse a pipeline that resets a native-USB chip after erasing it.

    On a native-USB ESP32-S2/S3, a reset after an erase reboots a blank chip
    with GPIO0 high: no app, so no USB, and the board needs a manual BOOT+RESET
    (smoke 2026-12-09). Refused, naming the stage:

    * an esptool step after an erase whose ``before`` resets: ``default_reset``,
      ``usb_reset``, or omitted (esptool's default is ``default_reset``);
    * a separate erase step (``erase``, ``esptool_rescue`` ``erase_flash``)
      whose ``after`` is explicitly ``hard_reset``, ``watchdog_reset`` or
      ``soft_reset``. The write session itself (``flash`` with ``erase_all``)
      may end in a reset: that one boots the new firmware.

    Raises ValueError; ``allow_reset_after_erase: true`` on the stage opts out.
    On an ESP32-S2, run :func:`fold_s2_erase_into_flash` first.
    """
    if family not in NATIVE_USB_FAMILIES:
        return
    erased = False
    for i, st in enumerate(stages):
        if not _is_esptool(st):
            continue
        stype = st.get("type")
        if st.get("allow_reset_after_erase"):
            if _is_erase(st) or st.get("erase_all"):
                erased = True
            continue
        before = _reset_mode(st.get("before"))
        if erased and before in _RESETTING_BEFORE:
            raise ValueError(
                f"stage {i} ({stype}): --before {before or 'default_reset (omitted)'} after an "
                f"erase on a native-USB {family} would reset a blank chip off USB (needs manual "
                "BOOT+RESET). Use before: no_reset (end the flash with after: watchdog_reset), "
                "or set allow_reset_after_erase: true on the stage"
            )
        if _is_erase(st):
            after = _reset_mode(st.get("after"))
            if after in _RESETTING_AFTER:
                raise ValueError(
                    f"stage {i} ({stype}): --after {after} on an "
                    f"erase on a native-USB {family} reboots the blank chip off USB (needs "
                    "manual BOOT+RESET). Use after: no_reset and keep the write in download "
                    "mode, or set allow_reset_after_erase: true on the stage"
                )
            erased = True
        elif st.get("erase_all"):
            erased = True


def has_effective_power_control(device: dict[str, Any] | None) -> bool:
    """True when the record names a power switch that really drops the board.

    From the record: ``require_power_drop: false`` (the board stays up when its
    power is cut) means no, and so does a learned ``power_control_effective``
    of false (its last presence-checked OFF left it enumerated; see
    :mod:`hil_controller.power_learning`); otherwise ``power_control`` um-hub /
    bridge-port, or a ``solenoid_channel``, means yes.
    """
    device = device or {}
    rpd = device.get("require_power_drop")
    if rpd is not None and not rpd:
        return False
    if learned_ineffective(device):
        return False
    pc = str(device.get("power_control") or "").strip().lower()
    if pc in ("um-hub", "bridge-port", "bridge-port:force"):
        return True
    return device.get("solenoid_channel") is not None


def s2_secrets_first(
    stages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Reorder an ESP32-S2 pipeline: secrets onto the OLD app's drive, then one flash.

    For a native-USB S2 with no power switch that works: nothing can reboot
    the new app after a secrets write (touch + ``--before no_reset
    --after watchdog_reset flash_id`` failed twice, matrix jobs f1350935 /
    3ecff3b0). What worked (Metro S2 job 896b4733): broker up first (so the
    old WipperSnapper app stays on USB), ``write_secrets_msc`` to the old app's
    drive, touch into the ROM, ONE ``write_flash`` with no erase (the drive and
    its secrets.json survive) ending in a watchdog reset that boots the new app
    with the new secrets. So:

    * ``launch_protomq`` first;
    * the first ``write_secrets_msc`` after the first esptool ``flash`` moves
      before that flash's ``enter_bootloader`` (or the flash);
    * the flash loses ``erase_all`` (and any esptool ``erase`` before it / a
      ``verify`` after it), runs ``--before no_reset --after watchdog_reset``;
    * ``power_cycle`` stages between the flash and the old secrets position,
      and the one right after it, are dropped (the watchdog reset boots).

    Only call it once the old app is known to be WipperSnapper (its drive keeps
    the secrets). Returns ``(stages, notes)``; unchanged when the shape does not
    match. The input is not mutated.
    """
    src = [dict(s) for s in stages]
    fi = next((i for i, s in enumerate(src) if s.get("type") == "flash" and _is_esptool(s)), None)
    if fi is None:
        return src, []
    si = next(
        (i for i in range(fi + 1, len(src)) if src[i].get("type") == "write_secrets_msc"), None
    )
    if si is None:
        return src, []
    secrets = src[si]
    flash = {
        **src[fi], "before": "no_reset", "after": "watchdog_reset",
    }
    flash.pop("erase_all", None)
    j = fi - 1
    while j >= 0 and src[j].get("type") == "erase":
        j -= 1  # an esptool erase before the flash is dropped (no erase at all)
    ei = j if j >= 0 and src[j].get("type") == "enter_bootloader" else fi
    head = [s for s in src[:ei] if s.get("type") not in ("erase", "launch_protomq")]
    entry = [src[ei]] if ei < fi else []
    middle = [
        s for s in src[fi + 1 : si]
        if s.get("type") not in ("power_cycle", "verify", "launch_protomq")
    ]
    tail = src[si + 1 :]
    if tail and tail[0].get("type") == "power_cycle":
        tail = tail[1:]
    out = [{"type": "launch_protomq"}, *head, secrets, *entry, flash, *middle, *tail]
    notes = [
        "esp32s2 without effective power control: secrets.json goes onto the old "
        "WipperSnapper app's drive first, then ONE write_flash (no erase, keeps the drive) "
        "ending in --after watchdog_reset boots the new firmware with it; power_cycle "
        "stages around the old secrets write dropped"
    ]
    return out, notes


def prefer_esptool_over_uf2(
    stages: list[dict[str, Any]], family: str | None, firmware_name: str
) -> tuple[list[dict[str, Any]], list[str]]:
    """Native-USB ESP32-S2/S3 + ``flasher: uf2-msc`` + a ``.bin`` image: use esptool.

    The UF2 route needs TinyUF2, which CircuitPython's touch did not reach on
    the Feather S2 TFT (it sat in the ROM, matrix jobs 291ae9e1 / 83fc7a97);
    the native esptool path flashed it from there (2e95fac9). A ``.uf2`` image
    cannot go through esptool, so those jobs are left alone (the uf2-msc stage
    then fails fast when the board is in its ROM). Each uf2-msc ``flash``
    becomes ``enter_bootloader`` (native_usb) + one esptool ``flash`` (S2:
    ``erase_all``, one session); uf2-msc ``enter_bootloader`` / ``erase`` are
    dropped.
    """
    if family not in NATIVE_USB_FAMILIES or not str(firmware_name).lower().endswith(".bin"):
        return [dict(s) for s in stages], []
    if not any(s.get("flasher") == "uf2-msc" for s in stages):
        return [dict(s) for s in stages], []
    out: list[dict[str, Any]] = []
    for st in stages:
        if st.get("flasher") != "uf2-msc":
            out.append(dict(st))
            continue
        if st.get("type") == "flash":
            out.append({"type": "enter_bootloader", "entry": "native_usb"})
            flash: dict[str, Any] = {
                "type": "flash", "offset": st.get("offset", "0x0"),
                "before": "no_reset", "after": "watchdog_reset",
            }
            if family == "esp32s2":
                flash["erase_all"] = True
            out.append(flash)
        elif st.get("type") not in ("enter_bootloader", "erase"):
            out.append({k: v for k, v in st.items() if k != "flasher"})
    return out, [
        f"{family}: flasher uf2-msc with a .bin image -> the native esptool path "
        "(1200-baud touch into the ROM, one write_flash at 0x0); TinyUF2 is not needed"
    ]
