"""Composable firmware-bench stages.

The flash/erase/touch/verify/reset cycle is expressed as an **ordered list of
stages** rather than a hardcoded sequence, so the UI/API can offer each step as
a separate field and operators can add, drop, reorder, or repeat them (e.g.
flash several images at different offsets). Each stage is a small dict::

    {"type": "flash", "flasher": "esptool", "offset": "0x0", "after": "no_reset"}

and dispatches to an existing adapter — :class:`EsptoolFlasher`,
:class:`PioUploadFlasher`, :class:`SolenoidHubAdapter`, ... — so "use an
existing adapter" is just another stage type. New mechanisms (the MSC
secrets writer, tinyuf2-install, picotool, ...) drop in by registering a
handler in :data:`STAGE_HANDLERS` without touching the orchestrator.

A stage handler is ``async (stage: dict, ctx: BenchContext) -> None``; it raises
:class:`StageError` (or any flasher error) to abort the pipeline. Handlers log
human-readable progress through :meth:`BenchContext.log_line`, which the
orchestrator wires to job events.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timezone
from typing import Any, NoReturn, Optional

import httpx

from hil_controller.adapters.analog_mux import AnalogMuxAdapter, AnalogMuxError
from hil_controller.adapters.board_identity import (
    MATCH,
    MISMATCH,
    UNREADABLE,
    UNRECORDED,
    compare_identity,
    compare_observed,
    normalize_mac,
    parse_base_mac,
    resolve_identity_mode,
)
from hil_controller.adapters.circuitpython import (
    assert_serial,
    serial_checkpoint,
    write_circuitpython,
)
from hil_controller.adapters.device_identify import read_identity_text
from hil_controller.adapters.esp_native_usb import native_usb_family, native_usb_flash_stages
from hil_controller.adapters.esp_usbip_bridge import (
    BridgePortPower,
    EspBridgeError,
    bridge_power_force,
)
from hil_controller.adapters.flashers.base import Artifact, FlasherError, FlasherToolFailed
from hil_controller.adapters.flashers.bossac import (
    SAMD51_APP_OFFSET,
    BossacFlasher,
    parse_bossac_device,
)
from hil_controller.adapters.flashers.esptool import (
    EsptoolFlasher,
    classify_boot_state,
    parse_chip_family,
    parse_flash_size_bytes,
    parse_mac,
)
from hil_controller.adapters.flashers.picotool import (
    PicotoolFlasher,
    needs_bootsel,
    parse_picotool_info,
)
from hil_controller.adapters.flashers.pio_upload import PioUploadFlasher
from hil_controller.adapters.flashers.uf2_msc import Uf2MscFlasher
from hil_controller.adapters.littlefs_secrets import (
    FsPartition,
    LittlefsSecretsError,
    build_littlefs_image,
    mask_secrets_doc,
    resolve_fs_partition,
)
from hil_controller.adapters.msc_secrets import (
    MscError,
    read_msc_files,
    render_secrets_json,
    resolve_msc_device,
    write_secrets_to_msc,
)
from hil_controller.adapters.power_verify import (
    ABSENT_CONFIRM_S,
    PowerBackfeedSuspectedError,
    PowerOffIneffectiveError,
    await_absent,
    probe_presence,
    resolve_require_power_drop,
    restore_after_ineffective,
    still_absent,
)
from hil_controller.adapters.serial_capture import SerialWriteError, write_serial_bytes
from hil_controller.adapters.solenoid_hub import (
    SolenoidHubAdapter,
    SolenoidHubError,
    SolenoidTiming,
)
from hil_controller.adapters.um_smart_hub import (
    UmHubError,
    UmHubPortPower,
    db_audit,
    port_power_for_device,
    uses_um_hub_power,
)
from hil_controller.adapters.ws_checkin_identity import (
    CheckinExpectation,
    parse_boot_out,
    same_mac,
)
from hil_controller.adapters.ws_i2c_inject import WsI2cInjectError, WsI2cProbeInjector
from hil_controller.adapters.ws_signal_inject import WsInjectError, WsSignalInjector
from hil_controller.redact import mask_values

#: secrets.json keys whose VALUES are credentials to mask in logs (last-4). The
#: username (anonymous / public playground) and routing fields stay visible.
_SECRET_KEY_HINTS = ("KEY", "TOKEN", "PASSWORD", "SECRET", "PAT")

log = logging.getLogger(__name__)


def _now_iso() -> str:
    """UTC wall-clock to millisecond precision, shared format across all bench
    logs (serial.log / flash.log / protomq.log) so events line up."""
    return datetime.now(UTC).isoformat(timespec="milliseconds")


#: Allow-list of command-output substrings surfaced to the LIVE job log when a job
#: requests ``log_level: "filtered"`` (the default ``"all"`` streams everything).
#: A line is shown if it contains ANY of these. This is the aggressive
#: low-verbosity view — the downloadable flash.log asset is always complete, so
#: prune/extend this freely without losing data. **To update the filtered view,
#: edit this list** (see docs/firmware-bench-logging.md). Keep it to lines an
#: operator wants at a glance: chip identity, flash/erase milestones, verify.
NOTABLE_LIVE_LINES = (
    "Chip is",
    "Chip type",
    "MAC:",
    "Detected flash size",
    "Crystal",
    "Features:",
    "Stub",
    "Configuring flash",
    "Erasing",
    "erased successfully",
    "Flash memory erased",
    "Writing at",
    "Wrote ",
    "Compressed",
    "Hash of data verified",
    "Verifying",
    "verify OK",
    "Leaving",
    "Hard resetting",
    "Staying in bootloader",
)


class StageError(RuntimeError):
    """A bench stage failed or was misconfigured."""


class WrongBoardError(StageError):
    """The board on the DUT's port is not the one its device record names.

    esptool read a MAC (or chip) that differs from the record's ``mac`` /
    ``chip``. Raised before anything is erased or written. No recovery, retry or
    power action follows: the job ends as an infra error, not a test verdict.
    """


class BoardIdentityError(StageError):
    """The record has a MAC but esptool could not read the board's (fail closed)."""


class HostUsbWedgedError(StageError):
    """``enter_bootloader`` exhausted every recovery (1200-touch → USB-JTAG reset
    → generous hub power-cycle) and the device's by-path serial node still never
    appeared. That signature — a DUT absent from the bus that no power-cycle
    brings back — points at a wedged host USB stack (the Pi's ``dwc_otg``, which
    is NOT runtime-rebindable) rather than a stuck board, so the controller can
    react by flagging the host for a reboot instead of just failing the job.

    Raised ONLY with host-level evidence (see
    :class:`~hil_controller.host_recovery.WedgeEvidence`): host-controller errors
    in dmesg, the DUT's parent hub gone, or an always-on peer device missing too.
    A single DUT that vanishes on its own raises :class:`DutLostError` instead."""


class PowerControlIneffectiveError(StageError):
    """A power-OFF left the DUT enumerated (``power_control_ineffective``).

    The power switch did nothing: a solenoid that no longer actuates, a port
    that ignores the request, a board powered from elsewhere. Power has been
    turned back ON (the known state). An **infra error**, never a test verdict,
    and never a host wedge: the host is fine, so it is never flagged for a
    reboot. ``require_power_drop: false`` (device field, or the stage key,
    which wins) tolerates it (logged) for a board known to keep power from
    another source. ``code`` is ``power_control_ineffective`` or, for a Smart
    USB Hub port whose read-back proved VBUS off, ``power_backfeed_suspected``.
    """

    code = "power_control_ineffective"


class DutLostError(StageError):
    """The DUT left USB and no recovery brought it back, but the host looks
    healthy (no host-controller errors, parent hub present, always-on peers
    present). That is a board problem, not a host wedge: typically a native-USB
    ESP32-S2 erased by this very job, which does not enumerate at all until BOOT
    (GPIO0) is held during RESET. The host is NOT flagged for a reboot; only the
    device is marked unavailable."""


#: esptool's own reset lines ("Hard resetting via RTS pin...", "Hard resetting
#: with a watchdog...", "Soft resetting..."): printed as the reset happens, at
#: the very end of the session. "Staying in bootloader" / "Leaving..." are not
#: resets of the app.
_ESPTOOL_RESET_LINE = re.compile(r"^\s*(?:Hard|Soft) resetting\b", re.MULTILINE)


def _reset_seen_in(argv: list[str], out: str, err: str, rc: Any) -> str:
    """Why this finished command reset the DUT just now, else ``""``.

    esptool: its reset line. ``picotool load -x`` / ``picotool reboot`` and
    ``bossac --reset`` / ``-R``: a successful exit (the reboot is their last act).
    """
    if _ESPTOOL_RESET_LINE.search(out or "") or _ESPTOOL_RESET_LINE.search(err or ""):
        return "esptool reset"
    if rc not in (0, None):
        return ""
    words = [str(a) for a in argv]
    joined = " ".join(words)
    if "picotool" in joined and ("reboot" in words or ("load" in words and "-x" in words)):
        return "picotool reboot"
    if "bossac" in joined and ("--reset" in words or "-R" in words):
        return "bossac reset"
    return ""


class _RecordingTransport:
    """Transport proxy that records every ``exec`` into a sink, then delegates.

    Wrapping ``dut_transport`` / ``hub_transport`` makes *every* CLI command a
    stage runs land in the flash.log transcript — not just esptool, but the
    solenoid power-cycle, the 1200-baud ``stty`` touch, ``udisksctl``/``mount``,
    and the ``tee`` of secrets.json. So the operator sees the equivalent
    command line for every step (the "verbose output" the bench promises),
    without each adapter having to thread its output back by hand. Non-``exec``
    attributes (``copy_to``, ``copy_from``, …) pass straight through.
    """

    def __init__(self, inner: Any, record: Callable[[list[str], Any], None]) -> None:
        self._inner = inner
        self._record = record

    async def exec(self, argv: list[str], **kwargs: Any) -> Any:
        result = await self._inner.exec(argv, **kwargs)
        try:
            self._record(list(argv), result)
        except Exception:  # noqa: BLE001 — a transcript sink must never break a stage
            log.warning("bench transcript sink raised", exc_info=True)
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


# --------------------------------------------------------------------------- #
# Shared context                                                              #
# --------------------------------------------------------------------------- #


@dataclass
class BenchContext:
    """Resources shared across stages in one firmware-bench run.

    ``dut_transport`` runs the flash/serial/MSC steps (the host physically
    holding the DUT). ``hub_transport`` runs the solenoid/MCP23017 power
    control — usually the same host, but kept separate so a future split bench
    can differ.

    A board enumerates *differently* in flash mode versus running its
    application, so two serial paths are tracked separately:

    * ``flash_serial_port`` — the bootloader/flash-mode ``/dev/serial/by-id/...``
      esptool/pio drive (used by the flash/erase/verify/touch stages).
    * ``log_serial_port`` — the application-mode CDC path that appears *after*
      flash + reboot, which the orchestrator attaches serial capture to.

    ``msc_filter`` locates the device's FAT mass-storage volume under
    ``/dev/disk/by-id`` (the ``write_secrets_msc`` stage resolves it live, since
    the volume only enumerates once the app is running). Each filter is supplied
    by the job (override) or the DUT profile assigned from the usbip page; per
    ``feedback_never_filter_usb_by_vid`` they match iSerial / by-id / label,
    never VID. ``artifact`` is the default image; individual ``flash`` stages
    may override ``path``/``offset`` to write additional images.
    """

    dut_transport: Any
    hub_transport: Any
    flash_serial_port: str
    log_serial_port: str = ""
    msc_filter: str = ""
    device: dict[str, Any] = field(default_factory=dict)
    #: Controller DB path, so DB-backed stages (e.g. select_i2c_strand resolving a
    #: strand's analog-mux route for this device) can query. "" disables lookup.
    db_path: str = ""
    artifact: Artifact | None = None
    workspace_dir: str = ""
    pio_env: str = ""
    esptool_chip: str = "auto"
    esptool_baud: int = 921600
    #: esptool spelling: "legacy" (underscores, v4 + v5), "v5" (hyphens) or
    #: "auto" (ask the host's esptool once; firmware-bench jobs default to auto).
    esptool_cli: str = "legacy"
    esptool_cli_cache: dict[str, str] = field(default_factory=dict)
    #: "esp32s2" / "esp32s3" for a native-USB board (see adapters/esp_native_usb.py),
    #: else None. Selects the 1200-baud touch + sysfs mode entry and keeps
    #: default_reset away from a USB-OTG (S2) chip.
    native_usb_family: str | None = None
    #: SAM application offset for the bossac flasher (0x4000 SAMD51 / 0x2000 SAMD21).
    bossac_offset: int = SAMD51_APP_OFFSET
    sudo: bool = False
    emit: Callable[[str], None] | None = None
    # secrets.json inputs — credentials are flat values keyed by convention
    # (IO_USERNAME / IO_KEY / WIFI_SSID / WIFI_PASSWORD); protomq_host/port are
    # the broker the freshly-flashed firmware should connect to (the port is
    # filled in after protomq launches and reports it).
    secrets: dict[str, str] = field(default_factory=dict)
    protomq_host: str = ""
    protomq_port: int = 0
    protomq_uid: str = ""
    #: The IO username a ``verify_checkin`` actually saw the DUT check in under
    #: (the topic prefix). Inject stages default to it, then to the job's
    #: ``IO_USERNAME`` secret, so they publish where the DUT listens.
    protomq_io_user: str = ""
    #: uid of a v1 (``<user>/wprsnpr/<uid>/...``) check-in seen by verify_checkin,
    #: kept apart from the v2 ``protomq_uid`` so a v1 send never hits a v2 topic.
    protomq_uid_v1: str = ""
    #: WipperSnapper ``Board ID`` / ``MAC Address`` read from the DUT's own
    #: ``wipper_boot_out.txt`` (print_boot_log). Check-in watchers use them to
    #: accept only this DUT's uid on a broker other boards also reach.
    dut_board_id: str = ""
    dut_mac: str = ""
    #: ``time.monotonic()`` when a stage last reset the DUT (see
    #: :func:`_stage_resets_dut`), and whether that happened while this job's
    #: broker was up. A DUT reset on a running broker may still be listed in
    #: protoMQ's ``state/clients`` from its old session, so check-in watchers
    #: then require a fresh check-in (:func:`_require_fresh_checkin`).
    #: ``launch_protomq`` clears the flag: a new broker has no old sessions.
    last_reset_at: float = 0.0
    reset_since_broker: bool = False
    #: Reset-stage bookkeeping (:func:`_note_reset` / :func:`_finish_reset`):
    #: ``last_reset_at`` is moved to when the reset took effect (a verified
    #: power drop, an esptool / picotool / bossac reset line), else to the end
    #: of the stage; a stage whose OFF was seen to do nothing leaves the
    #: previous mark (the board did not reset). Review F2 of PR #57.
    reset_marked: bool = False
    reset_ineffective: bool = False
    reset_before_stage: tuple[float, bool] | None = None
    #: Records every check-in on the job's broker from ``launch_protomq`` on
    #: (adapters/checkin_recorder.py), so ``verify_checkin`` also accepts a
    #: check-in that landed before its own watcher subscribed (infra 4).
    checkin_recorder: Any = None
    #: No-reset-after-check-in guard (:func:`_check_no_reset_after_checkin`):
    #: the serial.log size when the last ``verify_checkin`` passed, or None when
    #: disarmed (no check-in yet, or a stage that resets the DUT ran since).
    checkin_serial_offset: int | None = None
    #: Job ``params.assert_no_reset_after_checkin`` (default True).
    assert_no_reset_after_checkin: bool = True
    #: True when the DUT's USB is a UART bridge (CP210x / CH34x / FTDI): no
    #: 1200-baud touches, esptool's own reset on every session (infra 7).
    uart_bridge: bool = False
    #: The chip's flash size in bytes when known (params.chip_flash_size, a
    #: ``N<MB>`` in the build target / model, or an esptool flash_id this job
    #: ran); the flash stage refuses an image whose header asks for more.
    chip_flash_bytes: int | None = None
    #: Job ``params.patch_flash_size``: rewrite an oversized image header to the
    #: chip's size (esptool ``--flash-size``) instead of refusing the flash.
    patch_flash_size: bool = False
    #: Set once a 1200-baud touch has asked the DUT to reboot into its
    #: bootloader (bootloader_touch, or enter_bootsel without a BOOTSEL
    #: solenoid). An RP2 in BOOTSEL has no CDC node, so picotool_rescue then
    #: skips its serial-port pre-check unless the stage sets require_port.
    bootsel_via_touch: bool = False
    #: Real-IO-stack (staging / dev-lan) state shared by the ``io_*`` stages: the
    #: WipperSnapper device (group) key — from a stage param or captured from an
    #: ``io_ws_expect`` checkin — and the feed key the last ``io_api_component``
    #: create returned, so create → update → delete chain without repeating keys.
    io_device_key: str = ""
    io_feed_key: str = ""
    #: Full command transcript (argv + stdout/stderr + exit) of every command a
    #: stage runs, for a downloadable, self-verifiable flash.log.
    transcript: list[dict[str, Any]] = field(default_factory=list)
    #: Orchestrator-supplied hooks the pipeline can fire mid-cycle so resources
    #: spin up at the right moment: ``launch_protomq`` stands up the broker
    #: (returning ``(host, port)``) only once the chip is erased and about to be
    #: flashed; ``start_serial`` attaches serial capture *before* the reboot so
    #: the boot log is caught. Both are optional — the matching stage no-ops if
    #: unset.
    launch_protomq: Callable[[], Awaitable[tuple[str, int]]] | None = None
    encode_protobuf: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    #: Generic sender hooks into the job's protoMQ (see adapters/proto_send.py):
    #: ``encode_message(type, payload)`` validates + encodes + wraps one message,
    #: ``decode_protobuf(frames)`` decodes captured ``[{topic, hex}]`` by topic,
    #: ``protobuf_source()`` is ``{ref, sha, version}`` of the imported protos.
    encode_message: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    decode_protobuf: (
        Callable[[list[dict[str, Any]]], Awaitable[list[dict[str, Any]]]] | None
    ) = None
    protobuf_source: Callable[[], Awaitable[dict[str, str]]] | None = None
    start_serial: Callable[[], Awaitable[None]] | None = None
    #: Release / re-take the serial port around an esptool op that needs it. On a
    #: no-solenoid host the power-cycle fallback is an esptool reset over the DUT's
    #: SINGLE CDC port — which the running serial capture is holding, so they fight
    #: ("Could not configure port"). pause_serial drops the capture's port lock for
    #: the reset; resume_serial re-attaches it after, catching the boot/checkin log.
    #: No-ops when no capture is running (e.g. solenoid hosts never need them).
    pause_serial: Callable[[], Awaitable[None]] | None = None
    resume_serial: Callable[[], Awaitable[None]] | None = None
    #: Controller-local path of the live serial.log the capture writes to. When
    #: set, the inject stage watches it for a reset banner as a fast, unambiguous
    #: reboot signal (the device resets within ~1-2s of a crash, long before it
    #: can reconnect WiFi+MQTT to re-checkin).
    serial_log_path: str = ""
    serial_assert_offset: int = 0
    #: Controller-local path the ``serial_probe`` stage appends its per-probe
    #: transcript to; the orchestrator registers it as a downloadable job asset
    #: at teardown (``serial-probe.log``). "" disables the asset copy.
    probe_log_path: str = ""
    #: Controller-local JSONL file ``inject_protobuf`` appends one echo record to
    #: per send with ``echo`` on (sent JSON, broker echo, device replies); the
    #: orchestrator registers it as the ``proto-echo.jsonl`` job asset.
    proto_echo_path: str = ""
    #: Verbosity of the LIVE streaming job log (the event feed CI tails). One of:
    #:   "all"      — emit every stdout+stderr line of every command (default).
    #:   "filtered" — emit only the :data:`NOTABLE_LIVE_LINES` allow-list + a summary.
    #: The downloadable flash.log transcript is ALWAYS full verbosity regardless.
    #: Set per job via the ``log_level`` param (see docs/firmware-bench-logging.md).
    stream_log_level: str = "all"
    #: Controller-local path of the job's firmware image. ``bridge_rescue`` stages
    #: upload it to the bridge themselves, so it is never staged on a USB host.
    local_firmware_path: str = ""
    #: Solenoid channels of the DUT's host that feed a whole hub (host
    #: ``hub_feed_channels``). Stages never switch them, even when the device
    #: record names one as its ``solenoid_channel``.
    hub_feed_channels: frozenset[int] = frozenset()
    #: The DUT host's solenoid press timings (host ``solenoid_timing``); None =
    #: the defaults (2 ON presses 3 s apart, 3 s wait, one 3.0 s OFF press).
    solenoid_timing: SolenoidTiming | None = None
    #: OTHER devices on the DUT's host that should be enumerated right now (no
    #: on-demand channel of their own), as ``(serial_node, parent_hub_busid)``
    #: (a bare node string = parent unknown). Wedge evidence: a peer gone
    #: together with its parent hub points at the host USB stack; a peer gone
    #: under a present hub is that hub's ports switched off, not a wedge. Idle
    #: on-demand DUTs are off by design and are never listed.
    host_peer_nodes: list[Any] = field(default_factory=list)
    #: False when the DUT's USB lives on another box (esp-usbip-bridge DUTs
    #: attached over USB/IP): the local sysfs/dmesg then say nothing about it.
    usb_on_dut_host: bool = True
    #: What this job last did that can knock the DUT off USB by itself ("erase",
    #: "flash write", "reset", "blank flash" ...). A DUT that disappears after
    #: one of these is reported as lost, never as a host wedge.
    dut_disturbed: str = ""
    #: USB busids of the DUT's host that are infrastructure, never a DUT (host
    #: ``protected_usb_paths``, e.g. a smart hub's own controller). No stage may
    #: address them: :func:`run_stages` refuses the pipeline up front.
    protected_usb_paths: list[str] = field(default_factory=list)
    #: Board identity check (see :func:`_ensure_board_identity`): done once per
    #: job, before the first erase / flash / secrets write over esptool. The
    #: result is written to ``identity_path`` (controller-local JSON, registered
    #: as the ``identity.json`` job asset). ``verify_identity`` is the job's
    #: ``params.verify_identity``: ``"auto"`` (enforce when the record has a MAC,
    #: else off), ``"enforce"``, ``"observe"`` or ``"off"`` (bools: enforce/off).
    verify_identity: str | bool = "auto"
    identity_checked: bool = False
    identity_path: str = ""
    #: True once the native-USB entry saw the board in the USB-OTG ROM
    #: (``303a:0002``). No separate identity session may run there: the ROM
    #: drops off USB when an esptool session ends (job 4d1ffabb, 2026-12-09).
    rom_usb_otg: bool = False
    #: The identity mode (``enforce`` / ``observe``) a check is deferred with to
    #: the next destructive esptool session's own connect output ("" = none).
    identity_deferred_mode: str = ""
    #: True when the deferred board was already matched from its
    #: wipper_boot_out.txt: the session output is then a second check, and an
    #: unreadable one is only a warning (and hub recovery stays allowed).
    identity_prematched: bool = False
    #: Controller-local JSON describing the LittleFS secrets image a job wrote
    #: (partition + secrets.json with credential values masked).
    littlefs_secrets_path: str = ""
    #: Files on the DUT host that hold plaintext secrets (a LittleFS image, or a
    #: firmware image with one merged in); :func:`run_stages` deletes them when
    #: the pipeline ends, pass or fail.
    secret_files: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        # Route both transports through the recorder so every command — esptool,
        # solenoid, stty, udisksctl/mount, tee — is captured in the transcript.
        self.dut_transport = _RecordingTransport(self.dut_transport, self.record)
        self.hub_transport = _RecordingTransport(self.hub_transport, self.record)

    def _secret_values(self) -> list[str]:
        """Credential VALUES to mask in any logged text (read live from secrets).

        A value is sensitive if its key name looks like a credential
        (``*KEY``/``*PASSWORD``/``*TOKEN``/…) — so IO_KEY and WIFI_PASSWORD are
        masked, while IO_USERNAME / WIFI_SSID / routing stay readable. Computed
        per-call so anonymous creds derived just before the run are covered.
        """
        return [
            v
            for k, v in (self.secrets or {}).items()
            if v and any(h in k.upper() for h in _SECRET_KEY_HINTS)
        ]

    def mark_reset_effective(self, why: str = "") -> None:
        """The DUT's reset took effect now (check-ins before this are stale)."""
        self.last_reset_at = time.monotonic()
        self.reset_marked = True
        if why:
            log.debug("reset took effect: %s", why)

    def note_power_outcome(self, effective: bool, _detail: str = "") -> None:
        """A power-OFF outcome seen during a stage (power_verify observer)."""
        if effective:
            self.mark_reset_effective("power drop verified")
        else:
            self.reset_ineffective = True

    def log_line(self, msg: str) -> None:
        # Keep the message (and any command/arg it carries) intact, but mask any
        # credential value down to its last 4 chars before it reaches the log,
        # the live event stream, the API, or a downloaded asset.
        msg = mask_values(msg, self._secret_values())
        log.info("[bench] %s", msg)
        if self.emit is not None:
            try:
                self.emit(msg)
            except Exception:  # noqa: BLE001 — a log sink must never break a stage
                log.warning("bench log sink raised", exc_info=True)

    def make_flasher(self, which: str) -> Any:
        """Build the flasher backing a stage: ``esptool`` (default), ``pio``, or ``bossac``.

        The flasher runs on the recording ``dut_transport``, so every command
        it issues lands in the transcript without any per-flasher wiring.
        """
        if which == "pio":
            if not self.workspace_dir:
                raise StageError("pio-upload stage needs a workspace_dir (PlatformIO project root)")
            flasher: Any = PioUploadFlasher(
                transport=self.dut_transport,
                port=self.flash_serial_port,
                workspace_dir=self.workspace_dir,
                pio_env=self.pio_env,
                sudo=self.sudo,
            )
        elif which == "bossac":
            flasher = BossacFlasher(
                transport=self.dut_transport,
                port=self.flash_serial_port,
                sudo=self.sudo,
                app_offset=self.bossac_offset,
            )
        elif which == "uf2-msc":
            # Mounting the bootloader MSC volume always needs root, regardless of
            # the job's sudo flag, so force sudo here.
            flasher = Uf2MscFlasher(
                transport=self.dut_transport,
                port=self.flash_serial_port,
                sudo=True,
                app_offset=self.bossac_offset,
            )
        elif which == "picotool":
            flasher = PicotoolFlasher(
                transport=self.dut_transport,
                port=self.flash_serial_port,
                sudo=self.sudo,
            )
        elif which in ("esptool", "", None):
            flasher = EsptoolFlasher(
                transport=self.dut_transport,
                port=self.flash_serial_port,
                chip=self.esptool_chip,
                baud=self.esptool_baud,
                sudo=self.sudo,
                cli=self.esptool_cli,
                cli_cache=self.esptool_cli_cache,
                # USB-OTG ROM (ESP32-S2): a stub session ending in no_reset exits
                # the stub and drops download mode, so probes stay ROM-only.
                probe_no_stub=self.native_usb_family == "esp32s2",
            )
        else:
            raise StageError(
                f"unknown flasher {which!r} "
                "(expected 'esptool', 'pio', 'bossac', 'uf2-msc', or 'picotool')"
            )
        return flasher

    def record(self, argv: list[str], result: Any) -> None:
        """Capture one command's argv+stdout+stderr; stream it per ``stream_log_level``.

        The flash.log transcript ALWAYS gets the full output. The LIVE feed (CI logs)
        gets either everything (``"all"``, default) or just the
        :data:`NOTABLE_LIVE_LINES` allow-list (``"filtered"``). Either way it's one
        UTC-ms-timestamped event per command.
        """
        import shlex

        # Mask credential values to last-4 in BOTH the stored transcript (→ the
        # downloadable flash.log asset) and the live stream below. The command +
        # its args are preserved; only secret values are reduced — including the
        # secrets.json body that ``tee`` echoes to stdout.
        secrets = self._secret_values()
        cmd = mask_values(" ".join(shlex.quote(a) for a in argv), secrets)
        out = mask_values((getattr(result, "stdout", "") or "").rstrip(), secrets)
        err = mask_values((getattr(result, "stderr", "") or "").rstrip(), secrets)
        rc = getattr(result, "exit_status", 0)
        self.transcript.append(
            {"at": _now_iso(), "cmd": cmd, "exit": rc, "stdout": out, "stderr": err}
        )
        why = _reset_seen_in(argv, out, err, rc)
        if why:
            self.mark_reset_effective(why)

        head = f"{_now_iso()}  $ {cmd}  → exit {rc}"
        if self.stream_log_level == "filtered":
            # Aggressive allow-list: only the lines worth seeing at a glance, plus
            # the failing stderr tail. (Full detail is in the flash.log asset.)
            notable = [ln for ln in out.splitlines() if any(k in ln for k in NOTABLE_LIVE_LINES)]
            lines = [head]
            lines += [f"    {ln}" for ln in notable[:12]]
            if rc != 0 and err:
                lines.append("    [stderr] " + err.splitlines()[-1][:160])
        else:  # "all" (default) — everything
            lines = [head]
            lines += [f"    {ln}" for ln in out.splitlines()]
            lines += [f"    [stderr] {ln}" for ln in err.splitlines()]
        self.log_line("\n".join(lines))

    def transcript_text(self) -> str:
        """Render the full transcript as a human-readable flash.log."""
        blocks = []
        for i, e in enumerate(self.transcript, 1):
            at = e.get("at", "")
            head = f"===== command {i}{f' [{at}]' if at else ''}: exit {e['exit']} ====="
            b = [head, f"$ {e['cmd']}"]
            if e["stdout"]:
                b.append(e["stdout"])
            if e["stderr"]:
                b.append("--- stderr ---\n" + e["stderr"])
            blocks.append("\n".join(b))
        return "\n\n".join(blocks) + ("\n" if blocks else "")

    def stage_artifact(self, stage: dict[str, Any]) -> Artifact:
        """Resolve the image a flash/verify stage targets.

        A stage may carry its own ``path``/``offset`` (so successive stages can
        write different images); otherwise it falls back to the context's
        default ``artifact``.
        """
        path = stage.get("path") or (self.artifact.path if self.artifact else None)
        if not path:
            raise StageError(
                f"{stage.get('type')!r} stage has no image: set 'path' or a default artifact"
            )
        offset = stage.get("offset")
        if offset is None:
            offset = self.artifact.offset if self.artifact else 0
        elif isinstance(offset, str):
            offset = int(offset, 0)  # accept "0x10000" or "65536"
        return Artifact(
            path=path, kind=stage.get("kind", "bin"), offset=offset, label=stage.get("label")
        )


Handler = Callable[[dict[str, Any], BenchContext], Awaitable[None]]


# --------------------------------------------------------------------------- #
# Stage handlers (each reuses an existing adapter)                            #
# --------------------------------------------------------------------------- #


async def _diagnose_boot_state(
    stage: dict[str, Any], ctx: BenchContext, flasher: Any = None
) -> str:
    """Read the DUT's serial boot log and classify the failure state.

    Captures serial across the board's reset cycles (reconnecting, 50ms poll)
    and matches known ROM/bootloader/app strings — ``invalid header`` (blank/
    corrupt flash), a panic, the reset reason (``TG0WDT_SYS_RST``, ...), an app
    banner, or "waiting for download". Returns the state name and logs it; this
    is what tells the recovery which rectification to apply.
    """
    flasher = flasher or ctx.make_flasher("esptool")
    seconds = float(stage.get("diagnose_s", 15.0))
    # Boot-log baud is the ROM/app console rate (115200), NOT esptool_baud.
    baud = int(stage.get("serial_baud", 115200))
    ctx.log_line(f"diagnose: reading boot serial for {seconds:.0f}s to classify state")
    text = await flasher.read_boot_log(seconds=seconds, baud=baud)
    info = classify_boot_state(text)
    rr = info.get("reset_reason")
    ctx.log_line(f"detected boot state: {info['state']}" + (f" (reset reason: {rr})" if rr else ""))
    return str(info["state"])


async def _stage_diagnose(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Standalone detection stage: classify the board's current boot state."""
    await _diagnose_boot_state(stage, ctx)


async def _stage_enter_bootloader(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Get the DUT into the ROM download mode for esptool — detect, then rectify.

    Order matters and is the opposite of "reboot first":

    1. If esptool already syncs (``--before no_reset``), we're done.
    2. **App route** — loop the **1200-baud touch**, which flips a running
       TinyUSB app into the USB-Serial/JTAG ROM (same ``by-path``, different
       ``by-id``). This is the normal path and the *only* one used for healthy
       app-mode boards.
    3. If the touch never lands, **diagnose**: read the boot serial and classify
       (``invalid header`` = blank/corrupt flash boot-loop, a panic, etc.).
    4. **Rectify the blank/boot-loop state with the USB-Serial/JTAG reset**
       (``--before default_reset``): the touch can't help a board with no app,
       but esptool's reset pulls IO0 low so the chip enters the download loader
       and *holds* (the watchdog stops). Scoped to this state — not the app
       route.
    5. Only if that also fails do we power-cycle via the hub and retry.

    All esptool work that follows uses ``--before no_reset`` (the ROM drops out
    of download mode if reset is toggled once it's there), which the default
    stages set.

    For ``flasher: bossac`` / ``uf2-msc`` (SAM/SAMD51) the entry is the simpler
    1200-baud double-tap into the UF2/SAM-BA bootloader — no ROM/JTAG concept —
    handled by :func:`_enter_bootloader_sam`.
    """
    if stage.get("flasher") in ("bossac", "uf2-msc"):
        await _guard_uf2_on_native_esp(stage, ctx)
        await _enter_bootloader_sam(stage, ctx)
        return
    if stage.get("skip_uart_bridge"):
        ctx.log_line(
            "enter_bootloader: skipped on a UART-bridge board (the next esptool session's "
            "--before default_reset enters the ROM)"
        )
        return

    entry = str(stage.get("entry") or "auto").lower()
    if entry == "native_usb" or (entry == "auto" and ctx.native_usb_family):
        if await _enter_bootloader_native_usb(stage, ctx):
            return

    flasher = ctx.make_flasher("esptool")
    attempts = int(stage.get("attempts", 8))
    settle_s = float(stage.get("settle_s", 3.0))

    # Fail fast on an absent DUT (#23): with no serial node every esptool / stty
    # rung below fails after its own timeouts (minutes, dozens of invocations).
    # Give the node a few seconds to appear, then go straight to the one hub
    # recovery, which raises DutLostError / HostUsbWedgedError if it stays gone.
    port = ctx.flash_serial_port or ctx.log_serial_port
    if port and not await _await_serial_node(
        ctx, port, present=True, timeout_s=float(stage.get("node_wait_s", 5.0))
    ):
        ctx.log_line(f"{port} is not present on the DUT host: skipping the touch / reset ladder")
        if not stage.get("power_cycle", True):
            raise StageError(
                f"DUT serial node {port} absent (unpowered or unplugged?); recovery disabled"
            )
        await _recover_download_via_hub(stage, ctx, reason=f"serial node {port} absent")
        return

    if await flasher.is_in_download_mode():
        _remember_flash_size(ctx, getattr(flasher, "last_probe_text", ""))
        ctx.log_line("already in ROM download mode — no touch needed")
        return

    ctx.log_line(f"app mode: 1200-baud touch loop to enter download mode (≤{attempts} tries)")
    try:
        await flasher.enter_download_mode(
            attempts=attempts, settle_s=settle_s, on_line=ctx.log_line
        )
        _remember_flash_size(ctx, getattr(flasher, "last_probe_text", ""))
        ctx.log_line("device is in ROM download mode")
        return
    except FlasherError as exc:
        ctx.log_line(f"touch loop did not reach download mode ({exc})")

    if port and await _serial_node_gone(ctx, port):
        # The board left USB during the touch loop: the reset rungs can't reach it.
        # Two reads (_serial_node_gone): right after a 1200-baud touch, or on a
        # boot-looping blank board, the node flaps and one read can miss it.
        ctx.log_line(f"{port} vanished during the touch loop: skipping the reset rungs")
        if not stage.get("power_cycle", True):
            raise StageError(f"DUT serial node {port} vanished; recovery disabled")
        await _recover_download_via_hub(stage, ctx, reason=f"serial node {port} vanished")
        return

    # Detect why the touch failed, then rectify the blank/boot-loop state via the
    # USB-Serial/JTAG reset (the touch is useless on a board with no app).
    if stage.get("diagnose", True):
        state = await _diagnose_boot_state(stage, ctx, flasher)
    else:
        state = "unknown"
    if state == "blank_or_corrupt_flash":
        ctx.dut_disturbed = ctx.dut_disturbed or "blank flash"
    if ctx.native_usb_family == "esp32s2":
        ctx.log_line(
            "rectify skipped: no --before default_reset on a native-USB ESP32-S2 (its "
            "USB-OTG ROM drops off USB on reset when the flash is blank)"
        )
    elif state in ("blank_or_corrupt_flash", "bootloader_error", "app_panic", "unknown"):
        ctx.log_line("rectify: forcing download via USB-JTAG reset (--before default_reset)")
        if await flasher.force_download_via_reset(
            attempts=int(stage.get("reset_attempts", 40)), on_line=ctx.log_line
        ):
            ctx.log_line("device is in ROM download mode (via USB-JTAG reset)")
            return

    if not stage.get("power_cycle", True):
        raise StageError(
            "could not enter ROM download mode via touch or USB-JTAG reset (recovery disabled)"
        )
    await _recover_download_via_hub(stage, ctx, reason="touch + USB-JTAG reset failed")


def _boot_strap(stage: dict[str, Any], ctx: BenchContext) -> Callable[[], Awaitable[None]] | None:
    """A cold boot with BOOT (GPIO0) held, when the topology maps one.

    Reuses the RP2 BOOTSEL machinery (#40): ``bootsel_channel`` is the solenoid
    pressing the board's BOOT button, ``solenoid_channel`` its power. A stage can
    override either; the power channel still goes through the hub-feed check
    (a channel in ``ctx.hub_feed_channels`` powers a whole hub and is never
    cycled), and the adapter refuses a feed as well. None when either is
    missing or the power channel is a hub feed, so the caller reports "needs
    manual BOOT+RESET".
    """
    boot_ch = stage.get("bootsel_channel", ctx.device.get("bootsel_channel"))
    power_ch = stage.get("solenoid_channel", ctx.device.get("solenoid_channel"))
    if boot_ch is None or power_ch is None:
        return None
    if int(power_ch) in ctx.hub_feed_channels:
        ctx.log_line(
            f"BOOT strap unavailable: solenoid ch {power_ch} feeds a whole hub on this host "
            "and is never cycled"
        )
        return None
    inverted = bool(stage.get("bootsel_inverted", ctx.device.get("bootsel_inverted") or False))

    async def _strap() -> None:
        hub = _solenoid(ctx)
        try:
            await hub.bootsel_entry(
                power_channel=int(power_ch),
                bootsel_channel=int(boot_ch),
                inverted=inverted,
                off_s=_opt_float(stage, "off_s"),
                settle_s=float(stage.get("strap_settle_s", 1.5)),
                **_power_drop_kwargs(stage, ctx),
            )
        except PowerOffIneffectiveError as exc:
            raise _ineffective(ctx, exc) from exc
        except (SolenoidHubError, ValueError) as exc:
            raise StageError(f"BOOT-strap cold boot failed: {exc}") from exc

    return _strap


async def _enter_bootloader_native_usb(stage: dict[str, Any], ctx: BenchContext) -> bool:
    """1200-baud touch entry for a native-USB ESP32-S2/S3 (see esp_native_usb.py).

    Reads the board's USB identity from the host's sysfs (no esptool session,
    which on an S2 would itself drop download mode), touches a running app at
    1200 baud and watches where it lands. Returns True when the board is in the
    USB-OTG ROM (esptool-ready; ``ctx.flash_serial_port`` is updated to the
    host-local tty). Returns False when esptool's own ladder should take over:
    USB-Serial/JTAG (S3), or no ``hub_port_path`` to read. A blank / unpowered
    board raises :class:`StageError` ("needs manual BOOT+RESET"), never a
    host-wedge error.
    """
    from hil_controller.adapters.esp_native_usb import (
        UNKNOWN,
        USB_JTAG,
        NativeUsbEntryError,
        enter_rom_download,
    )

    if not ctx.usb_on_dut_host:
        # An esp-usbip-bridge DUT: hub_port_path is the bridge's port, and this
        # host's sysfs says nothing about it. Use the esptool ladder instead.
        ctx.log_line(
            "native-USB entry skipped: the DUT's USB is on another box (USB/IP); its "
            "sysfs mode cannot be read here, using the esptool probe ladder"
        )
        return False
    busid = ctx.device.get("hub_port_path")
    flasher = ctx.make_flasher("esptool")

    async def touch(port: str) -> None:
        flasher.port = port
        await flasher.bootloader_touch_1200(settle_s=0)

    await _boot_identity_before_touch(stage, ctx, str(busid) if busid else None)
    try:
        mode, port = await enter_rom_download(
            ctx.dut_transport,
            port=ctx.flash_serial_port,
            busid=str(busid) if busid else None,
            touch=touch,
            strap=_boot_strap(stage, ctx),
            attempts=int(stage.get("touch_attempts", 4)),
            touch_settle_s=float(stage.get("touch_settle_s", 8.0)),
            on_line=ctx.log_line,
        )
    except NativeUsbEntryError as exc:
        if ctx.native_usb_family == "esp32s3" and not stage.get("entry") == "native_usb_strict":
            # An S3's ROM is on USB-Serial/JTAG, which esptool's own reset ladder
            # (and hub recovery) can still reach: fall back rather than fail.
            ctx.log_line(f"native-USB entry: {exc}; falling back to the esptool ladder")
            return False
        # A blank board is a DUT problem, not a host one: DutLostError flags only
        # this device (no host reboot). The entry already waited ~15 s for it to
        # enumerate, so a board that is merely mid-reboot is not caught here.
        err = DutLostError if exc.blank else StageError
        raise err(f"enter_bootloader ({ctx.native_usb_family or 'native USB'}): {exc}") from exc
    if port and port != ctx.flash_serial_port:
        ctx.log_line(f"native-USB entry: esptool port {ctx.flash_serial_port!r} -> {port!r}")
        ctx.flash_serial_port = port
    if mode.kind == UNKNOWN:
        ctx.log_line(
            "native-USB entry: no hub_port_path to read the USB mode from; using the "
            "esptool probe ladder"
            + (" (ROM-only probes on this ESP32-S2)" if ctx.native_usb_family == "esp32s2" else "")
        )
        return False
    if mode.kind == USB_JTAG:
        ctx.log_line("native-USB entry: USB-Serial/JTAG; esptool's probe confirms download mode")
        return False
    # USB-OTG ROM (303a:0002): one esptool session per download-mode entry.
    ctx.rom_usb_otg = True
    ctx.log_line("device is in ROM download mode (native USB, no esptool probe)")
    return True


async def _boot_identity_before_touch(
    stage: dict[str, Any], ctx: BenchContext, busid: str | None
) -> None:
    """Read the running app's ``wipper_boot_out.txt`` MAC before the 1200-baud touch.

    Only for a native-USB ESP32-S2 whose identity check is on: its ROM allows no
    separate identity session (see :func:`_identity_without_session`), so this
    read-only look at the app's own drive is the one chance to compare the MAC
    with the record *before* anything is written. Skipped when the MAC is
    already known, the device has no ``msc_filter``, sysfs does not show an app
    with a mass-storage interface, or the stage sets ``read_boot_out: false``.
    Never fatal: without it the check falls back to the write session's own
    connect output.
    """
    from hil_controller.adapters.esp_native_usb import APP, usb_mode

    if ctx.dut_mac or ctx.native_usb_family != "esp32s2" or stage.get("read_boot_out") is False:
        return
    if not ctx.msc_filter or not busid:
        return
    try:
        if resolve_identity_mode(ctx.verify_identity, (ctx.device or {}).get("mac")) == "off":
            return
    except ValueError:
        return  # _ensure_board_identity reports the bad value
    try:
        mode = await usb_mode(ctx.dut_transport, busid)
    except Exception:  # noqa: BLE001 — best-effort
        return
    if mode.kind != APP or "08" not in mode.classes:
        return
    try:
        files = await read_msc_files(
            ctx.dut_transport, msc_filter=ctx.msc_filter, globs=("wipper_boot_out.txt",)
        )
    except Exception as exc:  # noqa: BLE001 — best-effort
        ctx.log_line(f"board identity: could not read wipper_boot_out.txt before the touch ({exc})")
        return
    for path, content in (files or {}).items():
        if path.rsplit("/", 1)[-1] == "wipper_boot_out.txt" and isinstance(content, str):
            _remember_boot_identity(ctx, content)
    if ctx.dut_mac:
        ctx.log_line(
            f"board identity: wipper_boot_out.txt of the running app says MAC {ctx.dut_mac} "
            "(read before the touch, no esptool session)"
        )


def _bridge_power(ctx: BenchContext) -> BridgePortPower | None:
    """The DUT's esp-usbip-bridge port power, when ``power_control`` selects it.

    ``power_control: bridge-port`` (or ``bridge-port:force``) switches the bridge
    hub port at ``hub_port_path`` through ``ctx.hub_transport``, which must then
    be the bridge host's :class:`~hil_controller.hosts.esp_bridge.EspBridgeTransport`.
    Returns None for every other device (the solenoid / esptool paths apply).
    """
    force = bridge_power_force(ctx.device)
    if force is None:
        return None
    from hil_controller.hosts.esp_bridge import bridge_client_of

    client = bridge_client_of(ctx.hub_transport)
    port = ctx.device.get("hub_port_path")
    if client is None or not port:
        raise StageError(
            f"power_control={ctx.device.get('power_control')!r} needs the DUT's hub host to "
            "be an esp-usbip-bridge and hub_port_path to be set"
        )
    return BridgePortPower(client, str(port), force=force)


def _switchable_channel(ctx: BenchContext) -> int | None:
    """The DUT's own solenoid channel, or None when it has none or the channel
    feeds a whole hub (host ``hub_feed_channels``): a hub-feed channel is never
    switched by a stage, it would power-cycle every board behind that hub."""
    channel = ctx.device.get("solenoid_channel")
    if channel is None:
        return None
    if int(channel) in ctx.hub_feed_channels:
        return None
    return int(channel)


def _solenoid(ctx: BenchContext) -> SolenoidHubAdapter:
    """The DUT host's solenoid hub, carrying its hub feeds: the adapter itself
    refuses to cut a hub-feed channel, whatever the stage asked for."""
    return SolenoidHubAdapter(
        transport=ctx.hub_transport,
        sudo=ctx.sudo,
        hub_feed_channels=ctx.hub_feed_channels,
        timing=ctx.solenoid_timing,
    )


def _opt_float(stage: dict[str, Any], key: str) -> float | None:
    """``stage[key]`` as a float, or None when unset (use the host default)."""
    value = stage.get(key)
    return None if value is None else float(value)


def _require_power_drop(stage: dict[str, Any] | None, ctx: BenchContext) -> bool:
    """``require_power_drop`` (default **true**): an OFF that leaves the DUT
    enumerated fails the stage as ``power_control_ineffective``. The stage key
    wins, then the device's own field (topology ``require_power_drop: false``
    for a board known to keep power from elsewhere: the miss is only logged)."""
    return resolve_require_power_drop(stage, ctx.device)


def _absent_confirm_s(stage: dict[str, Any] | None) -> float:
    """Stage ``absent_confirm_s``: how long the DUT must stay gone after an OFF."""
    return float((stage or {}).get("absent_confirm_s", ABSENT_CONFIRM_S))


def _dut_label(ctx: BenchContext) -> str:
    return str(ctx.device.get("id") or "the DUT")


def _serial_node_probe(ctx: BenchContext, path: str) -> Callable[[], Awaitable[bool]]:
    """Presence probe for OFF verification: ``test -e`` on the DUT host.

    Unlike :func:`_serial_node_present`, a transport error raises, which
    :func:`await_absent` counts as "still present": a check that could not run
    is never proof that the power dropped.
    """

    async def present() -> bool:
        res = await ctx.dut_transport.exec(["test", "-e", path])
        status = getattr(res, "exit_status", None)
        if status not in (0, 1):
            raise RuntimeError(f"test -e {path} exited {status}")
        return bool(status == 0)

    return present


def _power_drop_kwargs(stage: dict[str, Any], ctx: BenchContext) -> dict[str, Any]:
    """OFF-verification kwargs for :meth:`SolenoidHubAdapter.power_cycle` (and
    ``bootsel_entry``): the DUT's serial node, the stage's
    ``require_power_drop`` / ``disappear_timeout_s``. Empty when no node is known."""
    port = ctx.log_serial_port or ctx.flash_serial_port
    if not port:
        ctx.log_line("no serial node known for the DUT: the power-off is not verified")
        return {}
    return {
        "present": _serial_node_probe(ctx, port),
        "require_power_drop": _require_power_drop(stage, ctx),
        "disappear_timeout_s": float(stage.get("disappear_timeout_s", 10.0)),
        "absent_confirm_s": _absent_confirm_s(stage),
        "device": _dut_label(ctx),
        "on_line": ctx.log_line,
    }


def _ineffective(ctx: BenchContext, exc: PowerOffIneffectiveError) -> PowerControlIneffectiveError:
    ctx.log_line(f"ERROR: {exc}")
    err = PowerControlIneffectiveError(str(exc))
    err.code = exc.code
    return err


async def _fail_ineffective(
    ctx: BenchContext, err: PowerOffIneffectiveError, restore: Callable[[], Awaitable[Any]]
) -> NoReturn:
    """Switch back ON (keeping the error if that fails too), then fail the stage."""
    try:
        await restore_after_ineffective(restore, err)
    except PowerOffIneffectiveError as exc:
        raise _ineffective(ctx, exc) from exc
    raise _ineffective(ctx, err) from err


def _note_hold(ctx: BenchContext, hub: SolenoidHubAdapter, off_s: float | None) -> float:
    """The OFF hold that will be used; logs when a stage ``off_s`` is raised to
    the host's minimum ``off_hold_s``."""
    hold = hub.off_hold(off_s)
    if off_s is not None and hold > float(off_s):
        ctx.log_line(
            f"off_s {off_s}s is below this host's OFF hold {hold}s; using {hold}s "
            "(a stage may lengthen the hold, never shorten it)"
        )
    return hold


def _feed_note(ctx: BenchContext) -> str:
    channel = ctx.device.get("solenoid_channel")
    if channel is not None and int(channel) in ctx.hub_feed_channels:
        return f" (solenoid ch {channel} feeds a whole hub on this host; never switched)"
    return ""


def _has_hub_power(ctx: BenchContext) -> bool:
    """True when the DUT can be power-cycled (its own solenoid channel, a bridge
    port or a Smart USB Hub port)."""
    return (
        _switchable_channel(ctx) is not None
        or bridge_power_force(ctx.device) is not None
        or uses_um_hub_power(ctx.device)
    )


#: A DUT's own switched port: an esp-usbip-bridge hub port or a Smart USB Hub port.
PortPower = BridgePortPower | UmHubPortPower


def _um_hub_power(ctx: BenchContext) -> UmHubPortPower | None:
    """The DUT's Smart USB Hub port power, when ``power_control: um-hub``.

    The config is re-validated here (API port 1..6, ``hub_port_path`` = USB
    port n+1), so the hub's own ESP32-S3 controller port can never be reached.
    Every switch is written to the job log and the controller audit log.
    """
    try:
        return port_power_for_device(
            ctx.device,
            source=f"job-stage:{ctx.device.get('id') or ''}",
            audit=db_audit(ctx.db_path),
            on_line=ctx.log_line,
        )
    except ValueError as exc:
        raise StageError(
            f"power_control=um-hub on {ctx.device.get('id') or 'this device'}: {exc} "
            "(infra error, not a test verdict)"
        ) from exc


def _port_power(ctx: BenchContext) -> PortPower | None:
    """The DUT's switched port (Smart USB Hub or bridge), else None (solenoid/esptool)."""
    return _um_hub_power(ctx) or _bridge_power(ctx)


def _power_label(ctx: BenchContext, bridge: PortPower | None) -> str:
    if bridge is not None:
        return bridge.label
    return f"solenoid ch {ctx.device.get('solenoid_channel')}"


async def _hub_power_cycle(
    ctx: BenchContext,
    bridge: PortPower | None,
    *,
    off_s: float | None,
    settle_s: float,
    post_off_s: float = 0.0,
    stage: dict[str, Any] | None = None,
    verify: bool = True,
    bridge_off_s: float | None = None,
) -> None:
    """Power-cycle through the solenoid hub or the bridge hub port, OFF verified.

    ``off_s`` is the solenoid's long-press hold (None = the host's
    ``off_hold_s``, which is also the minimum) and, for a bridge port, the time
    spent off unless ``bridge_off_s`` gives that separately.

    When the DUT's serial node (bridge: its busid) is present before the OFF,
    it must leave the bus within the stage's ``disappear_timeout_s`` (default
    10 s) and stay gone for ``absent_confirm_s`` (default 4 s), and still be
    gone right before the ON. Otherwise the OFF had no effect: power goes back
    ON and :class:`PowerControlIneffectiveError` is raised (infra; never a host
    wedge), or only logged with ``require_power_drop: false``.

    Bridge calls are HTTP (not ``exec``), so they are logged explicitly to keep
    the job log as complete as the solenoid CLI transcript.
    """
    gone_timeout = float((stage or {}).get("disappear_timeout_s", 10.0))
    confirm_s = _absent_confirm_s(stage)
    required = _require_power_drop(stage, ctx)
    port = (ctx.log_serial_port or ctx.flash_serial_port) if verify else ""
    if bridge is None:
        channel = _switchable_channel(ctx)
        if channel is None:
            raise StageError(
                "no solenoid channel or bridge hub port to power-cycle" + _feed_note(ctx)
            )
        hub = _solenoid(ctx)
        _note_hold(ctx, hub, off_s)
        if verify and not port:
            ctx.log_line(
                f"no serial node known for the DUT: the OFF on solenoid ch {channel} "
                "is not verified"
            )
        try:
            await hub.power_cycle(
                int(channel),
                off_s=off_s,
                settle_s=settle_s,
                post_off_s=post_off_s,
                present=_serial_node_probe(ctx, port) if port else None,
                disappear_timeout_s=gone_timeout,
                absent_confirm_s=confirm_s,
                require_power_drop=required,
                device=_dut_label(ctx),
                on_line=ctx.log_line,
            )
        except PowerOffIneffectiveError as exc:
            raise _ineffective(ctx, exc) from exc
        except SolenoidHubError as exc:
            raise StageError(f"hub power-cycle failed on channel {channel}: {exc}") from exc
        return
    if bridge_off_s is not None:
        hold = bridge_off_s
    else:
        hold = 1.0 if off_s is None else off_s
    # Presence: the bridge's busid for a bridge port, the serial node for a
    # Smart USB Hub port (its read-back proves VBUS switched, not that the DUT
    # lost power: a back-powered board stays enumerated).
    present_fn: Callable[[], Awaitable[bool]] | None = None
    if verify:
        if isinstance(bridge, BridgePortPower):
            present_fn = bridge.present_checked  # a bridge error is not "gone"
        elif port:
            present_fn = _serial_node_probe(ctx, port)
        else:
            ctx.log_line(
                f"no serial node known for the DUT: the OFF on {bridge.label} is not verified"
            )
    err_cls = (
        PowerBackfeedSuspectedError
        if isinstance(bridge, UmHubPortPower)
        else PowerOffIneffectiveError
    )
    try:
        was_present: bool | None = False
        if present_fn is not None:
            was_present = await probe_presence(present_fn)
            if was_present is None:
                ctx.log_line(
                    f"{bridge.label}: presence check failed before the OFF; "
                    "the OFF cannot be verified"
                )
            elif not was_present:
                ctx.log_line(
                    f"{bridge.label}: {_dut_label(ctx)} absent before the OFF; "
                    "the OFF cannot be verified"
                )
        ctx.log_line(f"{bridge.label}: power off")
        try:
            await bridge.off()
        except UmHubError:
            if isinstance(bridge, UmHubPortPower):
                await bridge.restore_on_after_failed_off()
            raise
        check = bool(was_present) and present_fn is not None
        if (
            check
            and present_fn is not None
            and not await await_absent(
                present_fn, timeout_s=gone_timeout, poll_s=0.5, confirm_s=confirm_s
            )
        ):
            err = err_cls(device=_dut_label(ctx), backend=bridge.label, timeout_s=gone_timeout)
            if required:
                ctx.log_line(f"{bridge.label}: power on (the OFF had no effect)")
                await _fail_ineffective(ctx, err, bridge.on)
            ctx.log_line(f"WARNING: {err} (require_power_drop=false: continuing)")
            check = False
        await asyncio.sleep(hold + post_off_s)
        if check and present_fn is not None and not await still_absent(present_fn):
            err = err_cls(
                device=_dut_label(ctx),
                backend=bridge.label,
                timeout_s=gone_timeout,
                detail="device back on the bus before the ON, with its port still off",
            )
            if required:
                ctx.log_line(f"{bridge.label}: power on (the OFF did not hold)")
                await _fail_ineffective(ctx, err, bridge.on)
            ctx.log_line(f"WARNING: {err} (require_power_drop=false: continuing)")
        ctx.log_line(f"{bridge.label}: power on")
        await bridge.on()
    except (EspBridgeError, UmHubError) as exc:
        raise StageError(f"hub power-cycle failed on {bridge.label}: {exc}") from exc
    if settle_s > 0:
        await asyncio.sleep(settle_s)


async def _recover_download_via_hub(
    stage: dict[str, Any], ctx: BenchContext, *, reason: str
) -> None:
    """Cold-boot via the hub switch, then re-enter the ROM download mode.

    Used both when the 1200-baud touch never lands and to recover a wedged
    USB-Serial/JTAG write channel mid-flash: a power-cycle gives esptool a fresh
    USB endpoint. An *erased* S3 with no valid app comes back up directly in the
    ROM, so the follow-up ``enter_download_mode`` usually finds it already there;
    otherwise the 1200-touch flips it. Raises :class:`StageError` if the DUT has
    no solenoid channel (or bridge hub port) to cycle.
    """
    bridge = _port_power(ctx)
    channel = _switchable_channel(ctx)
    if channel is None and bridge is None:
        raise StageError(
            f"{reason}: no solenoid channel to power-cycle for recovery" + _feed_note(ctx)
        )
    # Recovery means clearing a wedge, so depower generously (long OFF hold +
    # depower settle) rather than a quick latch toggle — a brief off often won't
    # drop a wedged native-USB board's power. Tunable via the stage.
    # Solenoid: the host's off_hold_s unless the stage asks for longer (it can
    # never shorten it). A bridge port stays off 3 s by default.
    off_s = _opt_float(stage, "recover_off_s")
    if off_s is None:
        off_s = _opt_float(stage, "off_s")
    bridge_off = 3.0 if off_s is None else off_s
    post_off = float(stage.get("recover_post_off_s", 3.0))
    # Default ~0 (was a legacy 5.0 that defeated the tight-loop ROM-window catch
    # below): only the app-mode 1200-touch fallback uses this. Raise it only for a
    # board that must finish booting before that touch.
    boot_settle = float(stage.get("boot_settle_s", 0.01))
    attempts = int(stage.get("attempts", 8))
    settle_s = float(stage.get("settle_s", 3.0))
    ctx.log_line(
        f"recovery ({reason}): generous power-cycle {_power_label(ctx, bridge)} "
        f"(off {'host OFF hold' if off_s is None else f'{off_s}s'} + depower {post_off}s, "
        f"boot settle {boot_settle}s)"
    )
    # NO post-on settle here: the USB-Serial/JTAG reset below must catch the
    # ~1-2s ROM up-window that opens immediately after power-on, BEFORE any app
    # (CircuitPython, a healthy WS) boots and closes it. force_download_via_reset
    # is itself a tight retry loop that does the timing; sleeping boot_settle
    # first would miss the window on a native-USB board that boots an app in
    # ~1.6s. boot_settle is reserved for the app-mode 1200-touch fallback.
    # The recovery OFF is verified like any other: a DUT that stays enumerated
    # means the switch did nothing (PowerControlIneffectiveError, raised here,
    # before any host-wedge classification below).
    await _hub_power_cycle(
        ctx,
        bridge,
        off_s=off_s,
        settle_s=0.0,
        post_off_s=post_off,
        stage=stage,
        bridge_off_s=bridge_off,
    )
    flasher = ctx.make_flasher("esptool")
    port = ctx.flash_serial_port or ctx.log_serial_port
    if (
        port
        and ctx.native_usb_family != "esp32s2"  # the S2 path reads sysfs itself
        and not await _await_serial_node(
            ctx, port, present=True, timeout_s=float(stage.get("recover_node_wait_s", 10.0)),
            # Inside the ~1-2 s ROM window before a native-USB app boots: poll
            # fast so the reset below follows the node's appearance at once.
            poll_s=0.05,
        )
    ):
        # Still no serial node after a cold boot: no esptool rung can reach the
        # board, so classify now (DUT lost vs host wedge) instead of running
        # ~40 reset attempts against a missing tty (#23).
        await _raise_dut_absent(
            ctx, reason=reason, port=port,
            exc=FlasherError(f"{port} absent after the recovery power cycle"),
        )
    if ctx.native_usb_family == "esp32s2":
        # No default_reset on a USB-OTG ROM: a blank S2 drops off USB on it. Use
        # the touch + sysfs mode entry (it fails clearly when nothing enumerates).
        ctx.log_line("recovery: native-USB ESP32-S2, no --before default_reset; touch entry")
        if await _enter_bootloader_native_usb(stage, ctx):
            return
    # A freshly power-cycled erased/blank board boot-loops in normal mode — the
    # USB-Serial/JTAG reset catches it; fall back to the 1200-touch for an app.
    elif await flasher.force_download_via_reset(
        attempts=int(stage.get("reset_attempts", 40)), on_line=ctx.log_line
    ):
        ctx.log_line("device is in ROM download mode (after hub recovery, via USB-JTAG reset)")
        return
    # Not caught in the ROM window → it booted an app. Give it boot_settle to come
    # up fully, then take the app-mode 1200-touch route.
    if boot_settle > 0:
        await asyncio.sleep(boot_settle)
    try:
        await flasher.enter_download_mode(
            attempts=attempts, settle_s=settle_s, on_line=ctx.log_line
        )
    except FlasherError as exc:
        # Recovery fully exhausted. If the device's serial node never even
        # appeared on the host, this is a wedged host USB stack (dwc_otg) — a
        # power-cycle can't fix it, only a host reboot can — so raise the distinct
        # signal instead of a generic StageError.
        port = ctx.flash_serial_port or ctx.log_serial_port
        if port and not await _serial_node_present(ctx, port):
            await _raise_dut_absent(ctx, reason=reason, port=port, exc=exc)
        raise
    ctx.log_line("device is in ROM download mode (after hub recovery)")


async def _guard_uf2_on_native_esp(stage: dict[str, Any], ctx: BenchContext) -> None:
    """``flasher: uf2-msc`` on a native-USB ESP32-S2/S3 that sits in its ROM: fail fast.

    The UF2 route needs TinyUF2. CircuitPython 10 on the Feather S2 TFT did
    not reach it on 1200-baud touches (even after a power cycle) and the board
    sat in the ROM download mode instead (``303a:0002``, matrix jobs
    291ae9e1 / 83fc7a97), where the hammer can never land. The esptool path
    flashes from there (2e95fac9). A ``.bin`` job is rewritten to it at build
    time (firmware-bench); a ``.uf2`` job stops here with what to send instead.
    """
    if stage.get("flasher") != "uf2-msc" or not ctx.native_usb_family or not ctx.usb_on_dut_host:
        return
    from hil_controller.adapters.esp_native_usb import ROM, USB_JTAG, usb_mode

    busid = (ctx.device or {}).get("hub_port_path")
    try:
        mode = await usb_mode(ctx.dut_transport, str(busid) if busid else None)
    except Exception:  # noqa: BLE001 — unknown: let the flasher try
        return
    if mode.kind in (ROM, USB_JTAG):
        raise StageError(
            f"uf2-msc on a native-USB {ctx.native_usb_family}: the board is in its ROM "
            f"download mode ({mode.label()}), not TinyUF2, so a .uf2 cannot be copied. "
            "Flash the combined .bin through the esptool path instead (flasher esptool, the "
            "default for this board; enter_bootloader entry native_usb + one flash at 0x0) "
            "(infra error, not a test verdict)"
        )


async def _enter_bootloader_sam(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Get a SAM (SAMD51) DUT into its UF2 / SAM-BA bootloader.

    Shared by ``flasher: bossac`` (SAM-BA, confirmed via ``bossac -i``) and
    ``flasher: uf2-msc`` (UF2 bootloader, confirmed via the MSC drive appearing).
    SAM boards have no ROM-download / USB-JTAG mode: the only entry is the
    1200-baud double-tap, which reboots a running app into the resident
    bootloader (a freshly-erased board is already there). If the touch loop never
    lands and a solenoid channel exists, power-cycle once and retry — there is no
    esptool-style ``default_reset`` fallback for SAM.
    """
    which = stage.get("flasher", "uf2-msc")
    flasher = ctx.make_flasher(which)
    attempts = int(stage.get("attempts", 3))
    settle_s = float(stage.get("settle_s", 2.0))
    catch_s = float(stage.get("catch_s", 30.0))
    channel = _switchable_channel(ctx)
    # uf2-msc takes the tight 1200-touch hammer (catch_s); bossac (SAM-BA) the plain loop.
    supports_catch = which == "uf2-msc"

    def _kw() -> dict[str, Any]:
        kw: dict[str, Any] = {"attempts": attempts, "settle_s": settle_s, "on_line": ctx.log_line}
        if supports_catch:
            kw["catch_s"] = catch_s
        return kw

    if await flasher.is_in_bootloader():
        ctx.log_line(f"already in {which} bootloader — no touch needed")
        return

    # Tier 1: hammer the running/booting (possibly bootlooping) device into the
    # bootloader — the tight continuous 1200-touch catches its brief CDC window.
    ctx.log_line(f"tier1: 1200-touch hammer into {which} bootloader")
    try:
        await flasher.enter_bootloader(**_kw())
        ctx.log_line(f"device is in {which} bootloader")
        return
    except FlasherError as exc:
        ctx.log_line(f"tier1 hammer did not reach {which} bootloader ({exc})")

    bridge = _port_power(ctx)
    if not stage.get("power_cycle", True) or (channel is None and bridge is None):
        raise StageError(
            f"could not enter {which} bootloader via 1200-touch hammer "
            "(recovery disabled or no solenoid channel to power-cycle)"
        )
    # Solenoid: the host's off_hold_s unless the stage asks for longer.
    off_s = _opt_float(stage, "recover_off_s")
    bridge_off = 3.0 if off_s is None else off_s

    # Tier 2: power-cycle for a fresh boot window, then hammer (the hammer starts
    # immediately so it's effectively "power on into a running touch loop"). A few
    # rounds. NOTE: samd51_uf2's power double-tap is deliberately NOT used — a
    # power-off clears the RAM magic value the SAMD double-tap relies on (only a
    # reset preserves it, and the solenoid controls power, not reset).
    for r in range(int(stage.get("power_cycle_rounds", 2))):
        ctx.log_line(f"tier2 round {r + 1}: power-cycle {_power_label(ctx, bridge)}, then hammer")
        await _hub_power_cycle(
            ctx, bridge, off_s=off_s, settle_s=0.0, stage=stage, bridge_off_s=bridge_off
        )
        try:
            await flasher.enter_bootloader(**_kw())
            ctx.log_line(f"device is in {which} bootloader (after power-cycle round {r + 1})")
            return
        except FlasherError as exc:
            ctx.log_line(f"tier2 round {r + 1} did not reach {which} bootloader ({exc})")
    raise StageError(f"could not enter {which} bootloader after hammer + power-cycle recovery")


async def _stage_bootloader_touch(stage: dict[str, Any], ctx: BenchContext) -> None:
    flasher = ctx.make_flasher("esptool")  # the touch is a serial op, esptool owns the port
    settle = float(stage.get("settle_s", 2.0))
    ctx.log_line(f"1200-baud bootloader touch on {ctx.flash_serial_port} (settle {settle}s)")
    await flasher.bootloader_touch_1200(settle_s=settle)
    ctx.bootsel_via_touch = True


async def _retry_step(
    ctx: BenchContext, stage: dict[str, Any], *, label: str, do: Callable[[], Awaitable[Any]]
) -> Any:
    """Run ``do()``, retrying on :class:`FlasherError` until it succeeds or at
    least ``min_retry_s`` (default 10s) has elapsed since the first attempt.

    Always makes at least one attempt; the device's USB-Serial/JTAG glitches
    transiently, so a quick re-try usually catches it. Re-raises the last error
    once the window closes (the flash stage then escalates to a power-cycle).
    """
    min_s = float(stage.get("min_retry_s", 10.0))
    backoff = float(stage.get("retry_backoff_s", 2.0))
    deadline = time.monotonic() + min_s
    attempt = 0
    while True:
        attempt += 1
        try:
            return await do()
        except FlasherError as exc:
            if time.monotonic() >= deadline:
                raise
            ctx.log_line(
                f"{label} attempt {attempt} failed ({exc}); retrying (≥{min_s:.0f}s window)"
            )
            await asyncio.sleep(backoff)


def _job_io_user(ctx: BenchContext, stage: dict[str, Any] | None = None) -> str:
    """The IO username a broker stage should use for the DUT's topics.

    In order: the stage's explicit ``io_username``; the user a ``verify_checkin``
    saw the DUT check in under; the ``IO_USERNAME`` written to the DUT's
    secrets for this job (for a local broker with placeholder creds that is the
    job-derived anonymous user, see ``FirmwareBenchAdapter._maybe_derive_anon_io_creds``);
    ``"hil"`` only when there is nothing else. The DUT builds its topics from the
    username in its secrets, so a fixed ``"hil"`` published to the wrong topic.
    """
    explicit = (stage or {}).get("io_username")
    if explicit:
        return str(explicit)
    return ctx.protomq_io_user or (ctx.secrets or {}).get("IO_USERNAME") or "hil"


def _remember_boot_identity(ctx: BenchContext, boot_out: str) -> None:
    """Keep the DUT's WipperSnapper board id / MAC from its boot_out text."""
    board, mac = parse_boot_out(boot_out)
    if board:
        ctx.dut_board_id = board
    if mac:
        ctx.dut_mac = mac


def _checkin_expectation(ctx: BenchContext, stage: dict[str, Any]) -> CheckinExpectation:
    """What the DUT's check-in must look like, beyond the job's IO username.

    Each field, first one set wins: the stage's ``expect_uid`` /
    ``expect_board_id`` / ``expect_mac``; the ``Board ID`` / ``MAC Address`` from
    the DUT's own ``wipper_boot_out.txt`` (print_boot_log); the device record's
    ``ws_board_id`` / ``mac_address`` / ``mac``. The topology ``build_target`` is
    a PIO env (``adafruit_metro_esp32s2``), not a WipperSnapper board id
    (``metroesp32s2``), so it is not used. ``match_identity: false`` turns this
    off (the username filter always applies). Never derived from a check-in.
    """
    if stage.get("match_identity") is False:
        return CheckinExpectation()
    dev = ctx.device or {}
    _check_boot_identity_against_record(ctx, dev)
    board = stage.get("expect_board_id") or ctx.dut_board_id or dev.get("ws_board_id")
    mac = stage.get("expect_mac") or ctx.dut_mac or dev.get("mac_address") or dev.get("mac")
    return CheckinExpectation(
        uid=str(stage.get("expect_uid") or ""),
        board_id=str(board or ""),
        mac=str(mac or ""),
    )


def _check_boot_identity_against_record(ctx: BenchContext, dev: dict[str, Any]) -> None:
    """Fail when the boot_out identity and the device record name different boards.

    The boot_out is found through ``msc_filter``; a filter that points at another
    board's drive (rpi-hil003 QT Py, fixed in #49) would otherwise make the
    watcher adopt that board's identity, reject the real DUT and accept the
    other one. Only fields present on both sides are compared; MACs match in
    either byte order (WiFiNINA reports it reversed).
    """
    rec_board = str(dev.get("ws_board_id") or "").strip()
    rec_mac = str(dev.get("mac_address") or dev.get("mac") or "").strip()
    seen: list[str] = []
    want: list[str] = []
    if ctx.dut_board_id and rec_board and ctx.dut_board_id.strip() != rec_board:
        seen.append(f"board={ctx.dut_board_id}")
        want.append(f"board={rec_board}")
    if ctx.dut_mac and rec_mac and same_mac(ctx.dut_mac, rec_mac) is False:
        seen.append(f"mac={ctx.dut_mac}")
        want.append(f"mac={rec_mac}")
    if seen:
        raise StageError(
            f"boot_out identity {' '.join(seen)} doesn't match record {' '.join(want)} "
            f"(check msc_filter; this job read wipper_boot_out.txt via "
            f"msc_filter={ctx.msc_filter or '(unset)'})"
        )


def _flag(value: Any) -> bool:
    """A stage boolean that may arrive as a string from a form or shell caller."""
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


#: Stage types that reboot (or may reboot) the DUT. Recorded in
#: :attr:`BenchContext.last_reset_at` by :func:`_note_reset`.
RESET_STAGE_TYPES: frozenset[str] = frozenset({
    "power_cycle",
    "flash",
    "erase",
    "verify",  # esptool --before default_reset
    "diagnose",  # captures across reset cycles
    "enter_bootloader",
    "bootloader_touch",
    "enter_bootsel",
    "picotool_rescue",
    "esptool_rescue",
    "bossac_rescue",
    "bridge_rescue",
})


#: Stages that may make the DUT reboot on purpose (a crash-vs-graceful inject,
#: diagnose cycles): they disarm the no-reset-after-check-in guard too.
_EXPECTED_RESET_STAGES = frozenset({"inject_pixelwrite", "diagnose"})


def _stage_resets_dut(stage: dict[str, Any]) -> bool:
    stype = stage.get("type")
    if stype in RESET_STAGE_TYPES:
        return True
    if stype == "serial_probe":  # a ctrl_d poke soft-reboots the DUT
        return any(str(p).lower() == "ctrl_d" for p in stage.get("pokes") or [])
    return False


def _note_reset(stage: dict[str, Any], ctx: BenchContext) -> None:
    """A DUT-resetting stage starts: open its reset window.

    ``last_reset_at`` is provisionally the stage start; :func:`_finish_reset`
    settles it when the stage ends. During the stage it moves to the moment
    the reset is seen to take effect (:meth:`BenchContext.mark_reset_effective`:
    a verified power drop, an esptool / picotool / bossac reset), so a check-in
    the DUT makes during the stage's own settle is still after the mark, while
    a message from the old session that lands after the stage started but
    before the reset (a board still finishing its first check-in, a retry, a
    presence wait) is not.
    """
    if _stage_resets_dut(stage) or stage.get("type") in _EXPECTED_RESET_STAGES or (
        stage.get("expect_reset")
    ):
        # A deliberate reset after the check-in is not the DUT rebooting by itself.
        ctx.checkin_serial_offset = None
    if _stage_resets_dut(stage):
        ctx.reset_before_stage = (ctx.last_reset_at, ctx.reset_since_broker)
        ctx.reset_marked = False
        ctx.reset_ineffective = False
        ctx.last_reset_at = time.monotonic()
        if ctx.protomq_port:
            ctx.reset_since_broker = True


def _finish_reset(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Settle ``last_reset_at`` for a resetting stage that just ended (or failed).

    * a reset seen during the stage: its moment stays;
    * else, an OFF seen to do nothing (a tolerated ``power_control_ineffective``):
      the board never reset, so the previous mark and ``reset_since_broker``
      come back;
    * else (nothing observable: an unverified OFF, a touch, a uf2 copy): the
      end of the stage, the latest moment the reset can have landed.
    """
    if not _stage_resets_dut(stage) or ctx.reset_before_stage is None:
        return
    before, ctx.reset_before_stage = ctx.reset_before_stage, None
    if ctx.reset_marked:
        how = "the observed reset"
    elif ctx.reset_ineffective:
        ctx.last_reset_at, ctx.reset_since_broker = before
        how = "the previous reset (this stage's OFF did not drop the DUT)"
    else:
        ctx.last_reset_at = time.monotonic()
        how = "the stage end (no reset observed)"
    if ctx.checkin_recorder is not None:
        ctx.log_line(f"{stage.get('type')}: check-ins count as fresh from {how}")


def _require_fresh_checkin(ctx: BenchContext, stage: dict[str, Any]) -> bool:
    """True when only a check-in seen live by the watcher may count.

    protoMQ's ``state/clients`` list has no connect time, and a broker keeps a
    dead client listed until its keepalive expires. If the DUT was reset after
    this job's broker started, the DUT's uid in that list may be its session
    from before the reset, so the watcher ignores the list and waits for new
    traffic. A reset before the broker started cannot leave a stale session on
    it. The stage's ``fresh_checkin`` overrides either way.
    """
    if stage.get("fresh_checkin") is not None:
        return _flag(stage.get("fresh_checkin"))
    return ctx.reset_since_broker


def _checkin_watch_kwargs(
    ctx: BenchContext,
    stage: dict[str, Any],
    label: str,
    rejected: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Injector kwargs so its ``wait_for_checkin`` accepts only this job's DUT,
    and (after a reset) only a check-in made since that reset."""

    def _on_reject(uid: str, why: str) -> None:
        if rejected is not None:
            rejected[uid] = why
        ctx.log_line(f"{label}: ignoring {uid}, not the DUT under test ({why})")

    def _on_stale(uid: str) -> None:
        ctx.log_line(
            f"{label}: {uid} is listed on the broker, but that session may predate "
            "the DUT's last reset; waiting for a fresh check-in"
        )

    return {
        "expect": _checkin_expectation(ctx, stage),
        "on_reject": _on_reject,
        "fresh_only": _require_fresh_checkin(ctx, stage),
        "on_stale": _on_stale,
    }


def _reset_flags(stage: dict[str, Any]) -> str:
    """Human-readable ``--before/--after`` suffix for a stage's log line."""
    parts = []
    if stage.get("before"):
        parts.append(f"--before {stage['before']}")
    if stage.get("after"):
        parts.append(f"--after {stage['after']}")
    return f" ({' '.join(parts)})" if parts else ""


# --------------------------------------------------------------------------- #
# Board identity: right board on this port? (before anything is written)       #
# --------------------------------------------------------------------------- #


def _write_json_asset(path: str, doc: dict[str, Any]) -> None:
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
            fh.write("\n")
    except OSError:
        log.warning("could not write %s", path, exc_info=True)


async def _ensure_board_identity(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Check the board on the port is the record's, once per job, before writing.

    Called by every stage that erases or writes an ESP chip over esptool
    (``erase``, ``flash``, ``esptool_rescue`` erase/write,
    ``write_secrets_littlefs``). ``ctx.verify_identity`` (job
    ``params.verify_identity``) picks the mode, see
    :func:`board_identity.resolve_identity_mode`:

    * ``off`` (the default when the record has no MAC): no esptool session;
    * ``enforce`` (the default when it has one): read chip + MAC with one
      ROM-only esptool session at 115200 on the DUT's own host and compare.
      Mismatch: :class:`WrongBoardError` ``wrong board at <port>: expected
      <mac>, saw <mac>``, nothing written, no power switched. Unreadable while
      the record has a MAC: :class:`BoardIdentityError` (fail closed);
    * ``observe``: the same read, logged and written to ``identity.json``,
      never fatal (a mismatch is a WARNING line).

    A board in the USB-OTG ROM (every native-USB ESP32-S2, and an S3 whose
    touch landed on ``303a:0002``) gets no separate esptool session: the ROM
    drops off USB when the session ends and the write that follows finds no
    port (job 4d1ffabb: ``read_mac --no-stub --before no_reset --after
    no_reset`` succeeded, then the device never re-enumerated). See
    :func:`_identity_without_session`.

    Not wrapped in a retry or hub-power recovery: a failed read must never turn
    into a power cycle of a board that may not be ours.
    """
    if ctx.identity_checked:
        return
    device = ctx.device or {}
    device_id = str(device.get("id") or "")
    try:
        mode = resolve_identity_mode(ctx.verify_identity, device.get("mac"))
    except ValueError as exc:
        raise StageError(str(exc)) from exc
    if mode == "off":
        return
    ctx.identity_checked = True
    enforce = mode == "enforce"
    port = ctx.flash_serial_port
    raw_mac = device.get("mac")
    try:
        expected_mac = normalize_mac(raw_mac)
    except ValueError:
        msg = (
            f"device {device_id}: the recorded mac {raw_mac!r} is not a MAC address; fix "
            f"it with PATCH /v1/devices/{device_id} {{\"mac\": \"aa:bb:cc:dd:ee:ff\"}} "
            "or null"
        )
        if enforce:
            raise BoardIdentityError(
                f"{msg}. Nothing was written (infra error, not a test verdict)"
            ) from None
        ctx.log_line(f"WARNING: {msg}; observing without it")
        expected_mac = None
    expected_chip = device.get("chip")
    if _identity_session_unsafe(ctx):
        _identity_without_session(stage, ctx, mode, expected_mac, expected_chip)
        return
    flasher = ctx.make_flasher("esptool")
    ctx.log_line(
        f"board identity ({mode}): reading chip + MAC at {port} (record: "
        f"mac={expected_mac or 'none'}, chip={expected_chip or 'none'})"
    )
    # ``before`` is the destructive stage's own: no_reset when an earlier stage
    # already holds the chip in the ROM, else esptool's reset. The read itself
    # always ends without a reset and runs at 115200. A UART-bridge board always
    # gets esptool's DTR/RTS reset: an earlier probe may have left its ROM at
    # 921600, where a 115200 no_reset read gets "No serial data received"
    # (job 62045d4b), and the reset lands it back in the ROM at 115200.
    before = stage.get("before")
    if before != "default_reset" and await _uart_bridge_dut(ctx):
        before = "default_reset"
    try:
        text = await read_identity_text(flasher, before=before)
    except FlasherError as exc:
        text = f"{getattr(exc, 'stdout', '') or ''}\n{getattr(exc, 'stderr', '') or ''}"
        if not parse_base_mac(text):
            doc: dict[str, Any] = {
                "device_id": device_id, "port": port, "verdict": "unreadable", "mode": mode,
                "recorded": {"mac": expected_mac, "chip": expected_chip},
                "detail": f"esptool could not read the board: {exc}",
            }
            _write_json_asset(ctx.identity_path, doc)
            if enforce and expected_mac:
                raise BoardIdentityError(
                    f"could not read the board identity at {port} (record expects "
                    f"{expected_mac}): {exc}. Nothing was written (infra error, not a "
                    "test verdict)"
                ) from exc
            ctx.log_line(f"WARNING: board identity unreadable at {port} ({exc}); continuing")
            return
    check = compare_identity(
        port=port, text=text, expected_mac=expected_mac, expected_chip=expected_chip
    )
    doc = check.as_dict(device_id)
    doc["stage"] = stage.get("type")
    doc["mode"] = mode
    _write_json_asset(ctx.identity_path, doc)
    ctx.log_line(
        f"BOARD_IDENTITY verdict={check.verdict} mac={check.observed_mac} "
        f"chip={check.observed_chip} port={port} mode={mode}"
    )
    if check.verdict == MISMATCH:
        if enforce:
            raise WrongBoardError(
                f"{check.detail}. Nothing was erased or written and power was not touched: "
                "fix the cabling or the device record (infra error, not a test verdict)"
            )
        ctx.log_line(f"WARNING: {check.detail} (verify_identity=observe: continuing)")
        return
    if check.verdict == UNREADABLE:
        if enforce and expected_mac:
            raise BoardIdentityError(
                f"{check.detail}; the record expects {expected_mac}. Nothing was written "
                "(infra error, not a test verdict)"
            )
        ctx.log_line(f"WARNING: {check.detail}; continuing without an identity check")
        return
    if check.observed_mac and not ctx.dut_mac:
        # verify_checkin can then match this board's check-in before a boot_out read.
        ctx.dut_mac = check.observed_mac
    if check.verdict == UNRECORDED:
        ctx.log_line(
            f"{check.detail}: continuing. Record it with PATCH /v1/devices/{device_id} "
            f"{json.dumps(doc.get('record_with', {}).get('json', {}))} "
            "(also in the identity.json asset)"
        )
        return
    ctx.log_line(check.detail)


async def _uart_bridge_dut(ctx: BenchContext) -> bool:
    """True when the DUT's USB is a UART bridge (CP210x / CH34x / FTDI).

    From the record's ``usb.vid``, else from the DUT host's sysfs at
    ``hub_port_path`` (read-only; False when neither is known).
    """
    from hil_controller.adapters.device_identify import read_usb
    from hil_controller.adapters.esp_native_usb import UART_BRIDGE_VIDS

    usb = (ctx.device or {}).get("usb")
    if isinstance(usb, dict) and usb.get("vid"):
        return str(usb["vid"]).lower() in UART_BRIDGE_VIDS
    busid = (ctx.device or {}).get("hub_port_path")
    if not busid or not ctx.usb_on_dut_host:
        return False
    try:
        seen = await read_usb(ctx.dut_transport, str(busid))
    except Exception:  # noqa: BLE001 — unknown is "not a bridge"
        return False
    return bool(seen) and str((seen or {}).get("vid", "")) in UART_BRIDGE_VIDS


def _identity_session_unsafe(ctx: BenchContext) -> bool:
    """True when a separate esptool identity session would knock the board off USB.

    The USB-OTG ROM (``303a:0002``) loses download mode, and on the Metro S2
    the whole USB device, when an esptool session ends, even with
    ``--no-stub --after no_reset``. Every native-USB ESP32-S2 downloads over
    USB-OTG; an S3 does only when its touch landed there (most land on
    USB-Serial/JTAG, where the separate read is proven safe, job 73024d3c).
    """
    return ctx.rom_usb_otg or _native_s2(ctx)


def _identity_without_session(
    stage: dict[str, Any],
    ctx: BenchContext,
    mode: str,
    expected_mac: str | None,
    expected_chip: Any,
) -> None:
    """Board identity on a USB-OTG ROM, with no esptool session of its own.

    1. **Before writing**, from the MAC the board's running WipperSnapper app
       wrote to ``wipper_boot_out.txt`` (read this job by ``print_boot_log``,
       ``verify_checkin``, or the native-USB entry just before its touch). WS's
       MAC is the chip's base MAC. A mismatch stops the job with nothing
       written.
    2. Otherwise **deferred** to the destructive session itself: esptool prints
       the chip and ``MAC:`` when it connects, and
       :func:`_settle_deferred_identity` compares them once that session ends.
       esptool cannot be stopped between connecting and writing, so a wrong
       board has been written by then; the job fails right there, before any
       secrets write or check-in.
    """
    device = ctx.device or {}
    device_id = str(device.get("id") or "")
    port = ctx.flash_serial_port
    enforce = mode == "enforce"
    if not ctx.dut_mac:
        ctx.identity_deferred_mode = mode
        ctx.log_line(
            f"board identity ({mode}): no separate esptool session on this USB-OTG ROM "
            "(it drops off USB when a session ends) and no MAC from wipper_boot_out.txt; "
            f"checking the MAC this {stage.get('type') or 'esptool'} session prints when it "
            f"connects (record: mac={expected_mac or 'none'}, chip={expected_chip or 'none'})"
        )
        return
    try:
        seen = normalize_mac(ctx.dut_mac)
    except ValueError:
        seen = None
    if seen and expected_mac and same_mac(seen, expected_mac) is True:
        seen = expected_mac  # WiFiNINA-style reversed order is the same board
    check = compare_observed(
        port=port, observed_mac=seen, observed_chip=None,
        expected_mac=expected_mac, expected_chip=None,
    )
    doc = check.as_dict(device_id)
    doc.update(stage=stage.get("type"), mode=mode, method="wipper_boot_out.txt MAC Address")
    _write_json_asset(ctx.identity_path, doc)
    ctx.log_line(
        f"BOARD_IDENTITY verdict={check.verdict} mac={check.observed_mac} chip=? "
        f"port={port} mode={mode} source=wipper_boot_out.txt"
    )
    if check.verdict == MISMATCH:
        detail = (
            f"{check.detail} (MAC from wipper_boot_out.txt via msc_filter="
            f"{ctx.msc_filter or '(unset)'})"
        )
        if enforce:
            raise WrongBoardError(
                f"{detail}. Nothing was erased or written and power was not touched: fix "
                "the cabling, the device record or msc_filter (infra error, not a test "
                "verdict)"
            )
        ctx.log_line(f"WARNING: {detail} (verify_identity=observe: continuing)")
        return
    if check.verdict == UNRECORDED:
        ctx.log_line(
            f"{check.detail}: continuing. Record it with PATCH /v1/devices/{device_id} "
            f"{json.dumps(doc.get('record_with', {}).get('json', {}))}"
        )
        return
    if check.verdict == MATCH:
        ctx.log_line(f"{check.detail} (from wipper_boot_out.txt, no esptool session)")
        # Free second check: the write session's own connect output.
        ctx.identity_deferred_mode = mode
        ctx.identity_prematched = True


def _deferred_identity_text(result: Any) -> str:
    """The text of a finished esptool session (a FlashResult, str or FlasherError)."""
    if isinstance(result, str):
        return result
    out = getattr(result, "raw_stdout", None)
    if out is None:
        out = getattr(result, "stdout", "")
    err = getattr(result, "raw_stderr", None)
    if err is None:
        err = getattr(result, "stderr", "")
    return f"{out or ''}\n{err or ''}"


def _settle_deferred_identity(stage: dict[str, Any], ctx: BenchContext, text: str) -> None:
    """Check a deferred identity against a destructive session's own output.

    Called after the session that :func:`_identity_without_session` deferred to
    ends. A mismatch raises :class:`WrongBoardError` (enforce): the board WAS
    written, the job stops before secrets / check-in, and no retry, recovery or
    power action follows (it is a :class:`StageError`, not a FlasherError).
    """
    mode = ctx.identity_deferred_mode
    if not mode:
        return
    ctx.identity_deferred_mode = ""
    device = ctx.device or {}
    device_id = str(device.get("id") or "")
    port = ctx.flash_serial_port
    enforce = mode == "enforce"
    try:
        expected_mac = normalize_mac(device.get("mac"))
    except ValueError:
        expected_mac = None  # already refused / warned by _ensure_board_identity
    check = compare_identity(
        port=port, text=text, expected_mac=expected_mac, expected_chip=device.get("chip")
    )
    doc = check.as_dict(device_id)
    method = "connect output of the write session (checked after it)"
    if ctx.identity_prematched:
        method = f"wipper_boot_out.txt MAC Address, then the {method}"
    doc.update(stage=stage.get("type"), mode=mode, method=method)
    _write_json_asset(ctx.identity_path, doc)
    ctx.log_line(
        f"BOARD_IDENTITY verdict={check.verdict} mac={check.observed_mac} "
        f"chip={check.observed_chip} port={port} mode={mode} source=session-connect"
    )
    if check.verdict == MISMATCH:
        if enforce:
            raise WrongBoardError(
                f"{check.detail}. This {stage.get('type') or 'esptool'} session already "
                "wrote it (esptool cannot stop between connecting and writing on a USB-OTG "
                "ROM); the job stops here, before any secrets write or check-in. Fix the "
                "cabling or the device record (infra error, not a test verdict)"
            )
        ctx.log_line(f"WARNING: {check.detail} (verify_identity=observe: continuing)")
        return
    if check.verdict == UNREADABLE:
        if enforce and expected_mac and not ctx.identity_prematched:
            raise BoardIdentityError(
                f"{check.detail} in the {stage.get('type') or 'esptool'} session's connect "
                f"output; the record expects {expected_mac}. The job stops before any secrets "
                "write or check-in (infra error, not a test verdict)"
            )
        ctx.log_line(f"WARNING: {check.detail}; continuing without an identity check")
        return
    if check.observed_mac and not ctx.dut_mac:
        ctx.dut_mac = check.observed_mac
    if check.verdict == UNRECORDED:
        ctx.log_line(
            f"{check.detail}: continuing. Record it with PATCH /v1/devices/{device_id} "
            f"{json.dumps(doc.get('record_with', {}).get('json', {}))}"
        )
        return
    ctx.log_line(f"{check.detail} (from the session's connect output)")


def _identity_unconfirmed(ctx: BenchContext) -> bool:
    """True while an enforced deferred identity has not been confirmed yet: no
    hub-power recovery may run then (it could power-cycle a board that is not
    ours, the same rule as a failed identity read)."""
    if ctx.identity_deferred_mode != "enforce" or ctx.identity_prematched:
        return False
    try:
        return normalize_mac((ctx.device or {}).get("mac")) is not None
    except ValueError:
        return False


def _deferred_identity_on_failure(ctx: BenchContext, exc: BaseException) -> None:
    """A deferred-identity session failed: if its output already shows a wrong
    board (enforce), stop now instead of letting retries / hub recovery power-
    cycle a board that is not ours. A matching MAC in it settles the check (the
    board is ours: recovery may follow). Leaves the deferral pending otherwise."""
    if ctx.identity_deferred_mode != "enforce":
        return
    try:
        expected_mac = normalize_mac((ctx.device or {}).get("mac"))
    except ValueError:
        return
    text = _deferred_identity_text(exc)
    check = compare_identity(
        port=ctx.flash_serial_port, text=text,
        expected_mac=expected_mac, expected_chip=(ctx.device or {}).get("chip"),
    )
    if check.verdict == MISMATCH:
        ctx.identity_deferred_mode = ""
        raise WrongBoardError(
            f"{check.detail} (seen in a failed esptool session's connect output; it may "
            "have written part of the image). No retry or power recovery follows (infra "
            "error, not a test verdict)"
        ) from exc
    if check.verdict == MATCH:
        _settle_deferred_identity({"type": "esptool"}, ctx, text)


def _is_esptool(stage: dict[str, Any]) -> bool:
    return stage.get("flasher") in (None, "", "esptool")


@contextlib.asynccontextmanager
async def _serial_released(ctx: BenchContext) -> Any:
    """Pause the serial capture around a stage that needs the DUT's port.

    With the capture holding the port a 1200-baud touch never drops DTR
    (matrix job 291ae9e1) and esptool reads "multiple access on port?"
    (f1350935). Same as ``power_cycle reset_via: esptool``; a no-op when
    nothing is capturing.
    """
    if ctx.pause_serial is not None:
        await ctx.pause_serial()
    try:
        yield
    finally:
        if ctx.resume_serial is not None:
            await ctx.resume_serial()


def _native_s2(ctx: BenchContext) -> bool:
    """True for a native-USB ESP32-S2 (download mode does not survive a session)."""
    family = ctx.native_usb_family or native_usb_family(ctx.device, ctx.esptool_chip)
    return family == "esp32s2"


# --------------------------------------------------------------------------- #
# secrets.json for boards with no USB drive: LittleFS image via esptool        #
# --------------------------------------------------------------------------- #


def _require_wifi(stage: dict[str, Any], ctx: BenchContext, label: str) -> None:
    """Refuse a ``secrets.json`` with no Wi-Fi network.

    WipperSnapper halts on it ("Could not find network_type_wifi", matrix job
    d0aee9ea) and the job then times out much later at the check-in. The job's
    ``WIFI_SSID`` comes from its secrets, else the bench Wi-Fi
    (HIL_BENCH_WIFI_SSID, filled in by firmware-bench). A ``secrets_extra``
    that carries its own ``network_type_wifi``, or ``allow_no_wifi: true``,
    skips the check.
    """
    if stage.get("allow_no_wifi") or (ctx.secrets.get("WIFI_SSID") or "").strip():
        return
    extra = stage.get("secrets_extra")
    if isinstance(extra, dict) and isinstance(extra.get("network_type_wifi"), dict):
        if extra["network_type_wifi"].get("network_ssid"):
            return
    raise StageError(
        f"{label}: no Wi-Fi SSID for secrets.json: the job's secrets have no WIFI_SSID and "
        "the controller has no HIL_BENCH_WIFI_SSID. The board would halt with 'Could not "
        "find network_type_wifi'. Send secrets.WIFI_SSID / WIFI_PASSWORD, set "
        "HIL_BENCH_WIFI_SSID in run/controller.env, or set allow_no_wifi: true on the stage"
    )


def _render_job_secrets(stage: dict[str, Any], ctx: BenchContext, label: str) -> str:
    """The job's ``secrets.json`` body (same fields as ``write_secrets_msc``)."""
    extra = stage.get("secrets_extra")
    if extra is not None and not isinstance(extra, dict):
        raise StageError(f"{label}: secrets_extra must be a JSON object")
    io_url = stage.get("io_url") or ctx.protomq_host
    io_port = stage.get("io_port") or ctx.protomq_port
    if not io_url or not io_port:
        raise StageError(
            f"{label} needs a broker host+port, launch protomq before this stage, "
            "or set io_url/io_port on the stage"
        )
    _require_wifi(stage, ctx, label)
    return render_secrets_json(
        io_url=io_url,
        io_port=int(io_port),
        io_username=ctx.secrets.get("IO_USERNAME", ""),
        io_key=ctx.secrets.get("IO_KEY", ""),
        wifi_ssid=ctx.secrets.get("WIFI_SSID", ""),
        wifi_password=ctx.secrets.get("WIFI_PASSWORD", ""),
        extra=extra,
    )


def _littlefs_image(
    stage: dict[str, Any], ctx: BenchContext, label: str, *, firmware_offset: int = 0
) -> tuple[bytes, FsPartition]:
    """Build the LittleFS image holding ``/secrets.json`` for this job's board."""
    body = _render_job_secrets(stage, ctx, label)
    firmware_path = "" if stage.get("path") else ctx.local_firmware_path
    try:
        part, notes = resolve_fs_partition(
            stage=stage, device=ctx.device, firmware_path=firmware_path,
            firmware_offset=firmware_offset,
        )
        for note in notes:
            ctx.log_line(f"{label}: {note}")
        image = build_littlefs_image({"secrets.json": body}, part.size)
    except LittlefsSecretsError as exc:
        raise StageError(f"{label}: {exc}") from exc
    masked = mask_secrets_doc(json.loads(body))
    _write_json_asset(
        ctx.littlefs_secrets_path,
        {
            "partition": {
                "offset": f"0x{part.offset:X}", "size": part.size, "label": part.label,
                "source": part.source,
            },
            "path": "/secrets.json",
            "secrets.json": masked,
        },
    )
    io_url, io_port = masked.get("io_url"), masked.get("io_port")
    ctx.log_line(
        f"{label}: secrets.json (io_url={io_url}, io_port={io_port}) in a LittleFS image "
        f"for {part.describe()}"
    )
    return image, part


async def _upload_secret_file(ctx: BenchContext, data: bytes, name: str) -> str:
    """Copy *data* to the DUT host in a 0700 directory; returns the remote path.

    The file holds plaintext credentials: the local temp file is 0600 and
    removed at once, and the remote one is listed in ``ctx.secret_files`` so
    :func:`run_stages` deletes it when the pipeline ends.
    """
    import tempfile
    import uuid
    from pathlib import Path, PurePosixPath

    base = PurePosixPath(ctx.artifact.path).parent if ctx.artifact else PurePosixPath("/tmp/hil")
    remote_dir = base / f"secrets-{uuid.uuid4().hex[:8]}"
    remote = remote_dir / name
    await ctx.dut_transport.exec(["install", "-d", "-m", "700", str(remote_dir)])
    fd, local = tempfile.mkstemp(prefix="hil-secrets-", suffix=".bin")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        ctx.secret_files.append(str(remote))
        await ctx.dut_transport.copy_to(Path(local), remote)
    finally:
        try:
            os.unlink(local)
        except OSError:
            pass
    return str(remote)


async def _delete_secret_files(ctx: BenchContext, only: str | None = None) -> None:
    """Remove secrets-bearing files staged on the DUT host (best effort).

    All of them, or just *only*. Each lives alone in its own 0700 directory,
    which goes with it.
    """
    targets = [only] if only else list(ctx.secret_files)
    for remote in targets:
        if remote in ctx.secret_files:
            ctx.secret_files.remove(remote)
        parent = remote.rsplit("/", 1)[0]
        try:
            await ctx.dut_transport.exec(["rm", "-rf", parent])
        except Exception:  # noqa: BLE001 - cleanup must not mask the stage result
            log.warning("could not remove %s on the DUT host", parent, exc_info=True)


async def _littlefs_flash_segments(
    stage: dict[str, Any], ctx: BenchContext, artifact: Artifact
) -> tuple[list[tuple[int, str]], str]:
    """``flash`` with ``littlefs_secrets: true``: firmware + secrets image segments.

    Builds the LittleFS image for the board's filesystem partition, copies only
    that image to the DUT host, and returns ``[(fw_offset, firmware),
    (fs_offset, image)]`` for ONE ``write_flash`` (one esptool session: required
    on a native-USB ESP32-S2, harmless everywhere else; nothing padded) plus the
    remote image path to delete afterwards. A firmware image that already
    reaches into the filesystem partition is refused (esptool rejects
    overlapping segments): flash one that ends before it, or write the secrets
    with a write_secrets_littlefs stage after the flash.
    """
    label = "flash littlefs_secrets"
    offset = artifact.offset or 0
    image, part = _littlefs_image(stage, ctx, label, firmware_offset=offset)
    rel = part.offset - offset
    if rel < 0:
        raise StageError(
            f"{label}: the filesystem partition (0x{part.offset:X}) starts before the "
            f"firmware's flash offset 0x{offset:X}"
        )
    fw_size: int | None = None
    if not stage.get("path") and ctx.local_firmware_path:
        try:
            fw_size = os.path.getsize(ctx.local_firmware_path)
        except OSError:
            fw_size = None
    if fw_size is not None and fw_size > rel:
        raise StageError(
            f"{label}: the firmware image ({fw_size} bytes at 0x{offset:X}) reaches into the "
            f"filesystem partition at 0x{part.offset:X}; flash an image that ends before it "
            "(not filled to flash size) or add a write_secrets_littlefs stage after the flash"
        )
    remote = await _upload_secret_file(ctx, image, "littlefs-secrets.bin")
    ctx.log_line(
        f"{label}: one write_flash of the firmware at 0x{offset:X} + secrets.json in "
        f"LittleFS at 0x{part.offset:X}"
    )
    return [(offset, artifact.path), (part.offset, remote)], remote


async def _stage_write_secrets_littlefs(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Write ``secrets.json`` to a board with no USB drive, as a LittleFS image.

    For WipperSnapper boards that read ``/secrets.json`` from LittleFS (Huzzah32,
    Feather ESP32 V2, QT Py ESP32 Pico, ESP32-C3 / C5 / C6): builds the image
    for the board's filesystem partition (stage ``fs_offset``/``fs_size``, else
    the job firmware's partition table, else the WS boards definition) and
    writes it with its own ``write_flash`` (``before``/``after`` as on other
    esptool stages). Place it after ``flash``, before ``power_cycle``.

    A native-USB ESP32-S2 loses download mode between esptool sessions, so it
    takes the merged form instead (``littlefs_secrets: true`` on its ``flash``
    stage); set ``allow_separate_session: true`` to force this one.
    """
    label = "write_secrets_littlefs"
    if _native_s2(ctx) and not stage.get("allow_separate_session"):
        raise StageError(
            f"{label}: a native-USB ESP32-S2 loses ROM download mode between esptool "
            "sessions; set littlefs_secrets: true on its flash stage instead (one session)"
        )
    fw_offset = (ctx.artifact.offset or 0) if ctx.artifact else 0
    image, part = _littlefs_image(stage, ctx, label, firmware_offset=fw_offset)
    remote = await _upload_secret_file(ctx, image, "littlefs-secrets.bin")
    artifact = Artifact(path=remote, kind="bin", offset=part.offset, label="littlefs-secrets")
    before, after = stage.get("before"), stage.get("after")

    async def _do() -> Any:
        try:
            result = await ctx.make_flasher("esptool").flash(artifact, before=before, after=after)
        except FlasherError as exc:
            _deferred_identity_on_failure(ctx, exc)
            raise
        _settle_deferred_identity(stage, ctx, _deferred_identity_text(result))
        return result

    # Usually after a power_cycle, with the serial capture holding the DUT's
    # port: release it for the esptool sessions (identity read + write), then
    # re-attach for the boot / check-in log (no-op when nothing is capturing).
    if ctx.pause_serial is not None:
        await ctx.pause_serial()
    try:
        await _ensure_board_identity(stage, ctx)
        ctx.log_line(f"{label}: write_flash 0x{part.offset:X}" + _reset_flags(stage))
        await _retry_step(ctx, stage, label=label, do=_do)
    finally:
        await _delete_secret_files(ctx, only=remote)
        if ctx.resume_serial is not None:
            await ctx.resume_serial()
    ctx.log_line(f"{label}: secrets.json written to LittleFS at 0x{part.offset:X}")


async def _stage_erase(stage: dict[str, Any], ctx: BenchContext) -> None:
    which = stage.get("flasher", "esptool")
    before, after = stage.get("before"), stage.get("after")
    if _is_esptool(stage):
        await _ensure_board_identity(stage, ctx)
    ctx.log_line(f"erase via {which}" + _reset_flags(stage))

    async def _do() -> None:
        flasher = ctx.make_flasher(which)
        if isinstance(flasher, EsptoolFlasher):
            try:
                text = await flasher.erase_with_output(before=before, after=after)
            except FlasherError as exc:
                _deferred_identity_on_failure(ctx, exc)
                raise
            _settle_deferred_identity(stage, ctx, text)
        else:
            await flasher.erase()

    # Set BEFORE the call: an erase that fails partway can still leave it blank.
    ctx.dut_disturbed = "erase"
    await _retry_step(ctx, stage, label="erase", do=_do)


async def _stage_flash(stage: dict[str, Any], ctx: BenchContext) -> None:
    which = stage.get("flasher", "esptool")
    await _guard_uf2_on_native_esp(stage, ctx)
    artifact = ctx.stage_artifact(stage)
    before, after = stage.get("before"), stage.get("after")
    if _is_esptool(stage):
        await _ensure_board_identity(stage, ctx)
    segments: list[tuple[int, str]] | None = None
    secrets_remote = ""
    if stage.get("littlefs_secrets"):
        if not _is_esptool(stage):
            raise StageError("flash littlefs_secrets: only with the esptool flasher")
        # Firmware + LittleFS secrets as two segments of the same write_flash; a
        # later verify (no path of its own) still checks the firmware itself.
        segments, secrets_remote = await _littlefs_flash_segments(stage, ctx, artifact)

    erase_all = bool(stage.get("erase_all", False))
    if erase_all and which != "esptool":
        raise StageError(f"flash: erase_all is an esptool option (flasher {which!r})")
    flash_size = _image_flash_size_arg(stage, ctx, artifact) if _is_esptool(stage) else None

    async def _do() -> Any:
        flasher = ctx.make_flasher(which)
        if isinstance(flasher, EsptoolFlasher):
            try:
                if segments is not None:
                    result = await flasher.write_segments(
                        segments, before=before, after=after, erase_all=erase_all,
                        flash_size=flash_size,
                    )
                else:
                    result = await flasher.flash(
                        artifact, before=before, after=after, erase_all=erase_all,
                        flash_size=flash_size,
                    )
            except FlasherError as exc:
                _deferred_identity_on_failure(ctx, exc)
                raise
            # A deferred identity check (USB-OTG ROM) reads this session's own
            # connect banner; a wrong board stops the job before secrets/check-in.
            _settle_deferred_identity(stage, ctx, _deferred_identity_text(result))
            return result
        return await flasher.flash(artifact)

    try:
        await _flash_with_recovery(stage, ctx, which, artifact, erase_all, _do)
    finally:
        if secrets_remote:
            await _delete_secret_files(ctx, only=secrets_remote)


def _remember_flash_size(ctx: BenchContext, text: str) -> None:
    """Keep the chip's flash size from an esptool flash_id the job already ran
    (the download-mode probe prints "Detected flash size: 4MB")."""
    size = parse_flash_size_bytes(text or "")
    if size and ctx.chip_flash_bytes != size:
        ctx.chip_flash_bytes = size
        ctx.log_line(f"esptool: chip flash size {size // (1024 * 1024)}MB (flash_id)")


def _image_flash_size_arg(
    stage: dict[str, Any], ctx: BenchContext, artifact: Artifact
) -> str | None:
    """Refuse an image whose header asks for more flash than the chip has.

    A ``qtpy_esp32s3`` app with an 8 MB header written to a 4 MB QT Py ESP32-S3
    boot-looped the board off USB (error -110). The header that decides is the
    bootloader's in a combined image (at the chip's bootloader offset), else
    the image's own. The chip's size comes from ``ctx.chip_flash_bytes``
    (``params.chip_flash_size``, an ``N<MB>`` module code in the record's
    build target / model, or an esptool ``flash_id`` earlier in the job).

    Returns the esptool ``--flash-size`` to pass: the stage's own
    ``flash_size``, or (``params.patch_flash_size`` / stage
    ``patch_flash_size``) the chip's size for an oversized header; else None.
    Raises :class:`StageError` for an oversized header without the opt-in.
    Unknown sizes are logged and let through.
    """
    from hil_controller.adapters.board_identity import normalize_chip
    from hil_controller.adapters.esp_image import (
        esptool_flash_size_arg,
        esptool_patches_header,
        image_flash_bytes,
        parse_size,
    )

    explicit = stage.get("flash_size")
    if explicit:
        if str(explicit).lower() not in ("keep", "detect"):
            try:
                parse_size(explicit)
            except ValueError as exc:
                raise StageError(f"flash: {exc}") from exc
        return str(explicit)
    if stage.get("path") or not ctx.local_firmware_path:
        return None  # an image already on the DUT host: not readable here
    chip = (
        normalize_chip((ctx.device or {}).get("chip"))
        or normalize_chip(ctx.esptool_chip)
        or ctx.native_usb_family
    )
    found = image_flash_bytes(
        ctx.local_firmware_path, image_offset=artifact.offset or 0, chip=chip
    )
    if found is None:
        return None
    image_bytes, pos = found
    have = ctx.chip_flash_bytes
    mb = 1024 * 1024
    if have is None:
        ctx.log_line(
            f"flash: image header asks for {image_bytes // mb}MB flash (header at file "
            f"0x{pos:X}); the chip's flash size is unknown (set params.chip_flash_size), "
            "not checked"
        )
        return None
    if image_bytes <= have:
        ctx.log_line(
            f"flash: image header {image_bytes // mb}MB fits the chip's {have // mb}MB flash"
        )
        return None
    if (ctx.patch_flash_size or stage.get("patch_flash_size")) and not esptool_patches_header(
        image_offset=artifact.offset or 0, header_pos=pos, chip=chip
    ):
        raise StageError(
            f"flash: the image header asks for {image_bytes // mb}MB flash but the chip has "
            f"{have // mb}MB, and patch_flash_size cannot fix it here: esptool only rewrites a "
            f"header written exactly at the chip's bootloader offset ({chip or 'chip unknown'}"
            f"; this header is at file 0x{pos:X}, written at 0x{artifact.offset or 0:X}). Flash "
            "the build for this module. Nothing was written (infra error, not a test verdict)"
        )
    if ctx.patch_flash_size or stage.get("patch_flash_size"):
        size = esptool_flash_size_arg(have)
        ctx.log_line(
            f"flash: image header asks for {image_bytes // mb}MB but the chip has "
            f"{have // mb}MB: esptool rewrites the header (--flash-size {size}, "
            "patch_flash_size)"
        )
        return size
    raise StageError(
        f"flash: the image header asks for {image_bytes // mb}MB flash (header at file "
        f"0x{pos:X}) but this board's chip has {have // mb}MB. Written as is it boot-loops "
        "off USB (a qtpy_esp32s3 8MB app on a 4MB QT Py did, error -110). Flash the build "
        "for this module, or set params.patch_flash_size: true to let esptool rewrite the "
        "header (--flash-size). Nothing was written (infra error, not a test verdict)"
    )


async def _flash_with_recovery(
    stage: dict[str, Any],
    ctx: BenchContext,
    which: str,
    artifact: Artifact,
    erase_all: bool,
    _do: Callable[[], Awaitable[Any]],
) -> None:
    """The ``flash`` stage's write, with retries and hub-power recovery."""
    # Two layers of resilience: _retry_step re-tries transient glitches for the
    # ≥min_retry_s window; if the write is genuinely wedged ("Write timeout" on
    # the USB-Serial/JTAG — re-running on the same dead endpoint won't help),
    # power-cycle (fresh USB endpoint) → re-enter download → retry, up to
    # recover_attempts. pio / channel-less DUTs just surface the error.
    recover_attempts = int(stage.get("recover_attempts", 2))
    attempt = 0
    while True:
        ctx.log_line(
            f"flash {artifact.path} @ 0x{(artifact.offset or 0):X} via {which}"
            + (" (--erase-all: erase + write + hash verify in one session)" if erase_all else "")
            + _reset_flags(stage)
        )
        # --erase-all blanks the chip first: a board lost after it is an erase.
        ctx.dut_disturbed = "erase" if erase_all else (ctx.dut_disturbed or "flash write")
        try:
            result = await _retry_step(ctx, stage, label="flash", do=_do)
            if result.bytes_written:
                ctx.log_line(f"wrote {result.bytes_written} bytes in {result.elapsed_s:.1f}s")
            return
        except FlasherError as exc:
            attempt += 1
            recoverable = (
                which == "esptool"
                and attempt <= recover_attempts
                and _has_hub_power(ctx)
                and stage.get("recover", True)
            )
            if recoverable and _identity_unconfirmed(ctx):
                # The deferred identity check has not seen this board's MAC yet:
                # never power-cycle a board that may not be ours (fail closed).
                ctx.identity_deferred_mode = ""
                raise BoardIdentityError(
                    f"flash failed before esptool printed the board's MAC ({exc}); with "
                    "verify_identity=enforce and the board not yet confirmed, no hub-power "
                    "recovery is attempted (infra error, not a test verdict)"
                ) from exc
            if not recoverable:
                raise
            ctx.log_line(
                f"flash failed after retries ({exc}); recovering (retry {attempt}/{recover_attempts})"  # noqa: E501
            )
            await _recover_download_via_hub(stage, ctx, reason="flash write wedged")


async def _stage_verify(stage: dict[str, Any], ctx: BenchContext) -> None:
    artifact = ctx.stage_artifact(stage)
    ctx.log_line(f"verify {artifact.path} @ 0x{(artifact.offset or 0):X}" + _reset_flags(stage))

    async def _do() -> None:
        flasher = ctx.make_flasher("esptool")  # only esptool implements verify_flash
        await flasher.verify(artifact, before=stage.get("before"), after=stage.get("after"))

    await _retry_step(ctx, stage, label="verify", do=_do)
    ctx.log_line("verify OK")


async def _stage_launch_protomq(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Stand up the per-session protomq broker, recording its ports on the ctx.

    Placed *after* erase and just before flash so a broker is never started for
    a run that fails to even erase the chip (which used to orphan a node on the
    MQTT port). The ``write_secrets_msc`` stage reads the host/port set here.
    """
    if ctx.launch_protomq is None:
        ctx.log_line("launch_protomq: no launcher bound on context; skipping")
        return
    if ctx.protomq_port:
        ctx.log_line(f"protomq already up on {ctx.protomq_host}:{ctx.protomq_port}; skipping")
        return
    host, port = await ctx.launch_protomq()
    if not port:
        # A broker that never announced (bound) its MQTT port must fail HERE, not
        # later in write_secrets_msc with a port-0 secrets file (#21: two
        # brokers on the fixed protoMQ ports collide).
        raise StageError(
            "launch_protomq: the broker reported no MQTT port (bind failed? another "
            "protoMQ on the same ports?); see protomq.log"
        )
    ctx.protomq_host, ctx.protomq_port = host, int(port)
    ctx.reset_since_broker = False
    if stage.get("record_checkins", True) and ctx.checkin_recorder is None:
        from hil_controller.adapters.checkin_recorder import CheckinRecorder

        recorder = CheckinRecorder(host, int(port))
        if await recorder.start():
            ctx.checkin_recorder = recorder
            ctx.log_line("check-in recorder: listening on the job broker from now on")
        else:
            await recorder.stop()
            ctx.log_line("check-in recorder: could not subscribe; verify_checkin listens live only")


async def _stage_start_serial_log(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Attach serial capture *now* (before a following reboot) to catch bootlog.

    Run before the final power-cycle so the very first lines the freshly-flashed
    app prints on boot are captured, rather than starting capture only after the
    device has already rebooted.
    """
    if ctx.start_serial is None:
        ctx.log_line("start_serial_log: no serial starter bound on context; skipping")
        return
    await ctx.start_serial()


async def _raise_dut_absent(
    ctx: BenchContext, *, reason: str, port: str, exc: BaseException
) -> None:
    """The DUT's serial node never came back after full recovery: classify it.

    Raises :class:`HostUsbWedgedError` only with host-level evidence
    (:func:`~hil_controller.host_recovery.gather_wedge_evidence`): host-controller
    errors in dmesg, the DUT's parent hub gone, or an always-on peer missing.
    Otherwise it is this board alone, e.g. a native-USB ESP32-S2 this job just
    erased, and :class:`DutLostError` is raised: the host is not flagged.
    """
    from hil_controller.host_recovery import gather_wedge_evidence

    busid = ctx.device.get("hub_port_path") if ctx.usb_on_dut_host else None
    peers = ctx.host_peer_nodes if ctx.usb_on_dut_host else []
    evidence = await gather_wedge_evidence(
        ctx.dut_transport, busid=str(busid) if busid else None, peer_nodes=peers
    )
    detail = evidence.describe()
    ctx.log_line(f"DUT absent after recovery; host evidence: {detail}")
    if evidence.wedged:
        raise HostUsbWedgedError(
            f"{reason}: serial node {port!r} absent after full recovery "
            "(touch + USB-JTAG reset + hub power-cycle) and the host shows it too "
            f"({detail}) — host USB stack likely wedged"
        ) from exc
    after = f" right after this job's {ctx.dut_disturbed}" if ctx.dut_disturbed else ""
    if evidence.peers_ports_off:
        # Other boards under a present hub are gone too: that hub's downstream
        # ports are off (e.g. a smart hub whose controller reset), not a blank DUT.
        raise DutLostError(
            f"{reason}: DUT serial node {port!r} absent after full recovery{after}, and "
            f"other boards under the same (present) hub are gone too "
            f"({', '.join(evidence.peers_ports_off)}): the hub's downstream ports are "
            f"off. Not a host USB wedge: the host is NOT flagged for a reboot. Switch "
            "the hub's ports back on (host power-up, e.g. POST /v1/hosts/<host>/power-up) "
            f"and retry ({detail}; infra error, not a test verdict)"
        ) from exc
    raise DutLostError(
        f"{reason}: DUT serial node {port!r} absent after full recovery{after}, but the "
        f"host looks healthy ({detail}). Not a host USB wedge: the host is NOT flagged "
        "for a reboot. A blank native-USB ESP32-S2/S3 (no app) does not enumerate until "
        "BOOT (GPIO0) is held during RESET: needs manual BOOT+RESET, then a reflash "
        "(infra error, not a test verdict)"
    ) from exc


async def _serial_node_present(ctx: BenchContext, path: str) -> bool:
    """True if the DUT's by-path serial node currently exists on the DUT host."""
    if not path:
        return False
    try:
        res = await ctx.dut_transport.exec(["test", "-e", path])
    except Exception:  # noqa: BLE001 — a transport hiccup means "can't confirm present"
        return False
    return getattr(res, "exit_status", 1) == 0


async def _await_serial_node(
    ctx: BenchContext, path: str, *, present: bool, timeout_s: float, poll_s: float = 0.5
) -> bool:
    """Poll until the by-path serial node reaches the desired presence, or time out.

    Bounded by the clock and by the number of *poll_s* polls, whichever ends
    first (so a slow transport can't stretch it, and tests with a patched sleep
    don't wait in real time). The node is checked again as soon as each poll's
    sleep ends, so a fast *poll_s* adds at most that much after the node appears.
    """
    poll_s = max(0.01, float(poll_s))
    deadline = time.monotonic() + timeout_s
    for _ in range(max(1, int(timeout_s / poll_s) + 1)):
        if await _serial_node_present(ctx, path) == present:
            return True
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(poll_s)
    return False


async def _serial_node_gone(ctx: BenchContext, path: str, *, gap_s: float = 0.25) -> bool:
    """True only when two reads *gap_s* apart both find the node absent."""
    if await _serial_node_present(ctx, path):
        return False
    await asyncio.sleep(gap_s)
    return not await _serial_node_present(ctx, path)


def _esptool_resettable(device: dict[str, Any]) -> bool:
    """True when the esptool soft-reset fallback can work: esptool only speaks
    to Espressif ROMs, so an RP2040/SAMD/nRF DUT can never be reset this way
    (it just retries ``flash_id`` into serial noise — see issue #16)."""
    if str(device.get("flasher") or "").strip().lower() == "esptool":
        return True
    text = " ".join(
        str(device.get(k) or "") for k in ("build_target", "model", "id")
    ).lower()
    return "esp32" in text or "esp8266" in text


async def _stage_power_cycle(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Cold-boot the DUT via its solenoid channel; fall back to esptool reset.

    Drives the cycle by **detection, not fixed timers**: if the DUT's by-path
    serial node was present, power off and *await it disappearing* (proves the
    rail actually dropped — a brief off won't always depower a native-USB board),
    then power on and *await it re-enumerating* before proceeding. Falls back to
    the old timed ``power_cycle`` when no serial node is known or detection is
    disabled (``await_enumeration: false``). Per the no-solenoid-channel
    decision, an unmapped device degrades to an esptool soft reset with a warning
    rather than failing the run.
    """
    channel = _switchable_channel(ctx)
    if channel is None and ctx.device.get("solenoid_channel") is not None:
        ctx.log_line("power_cycle: using the esptool reset" + _feed_note(ctx))
    bridge = _port_power(ctx)
    force_esptool = str(stage.get("reset_via") or "").lower() in ("esptool", "soft_reset", "reset")
    ctx.dut_disturbed = ctx.dut_disturbed or "reset"
    if (channel is None and bridge is None) or force_esptool:
        if not _esptool_resettable(ctx.device):
            raise StageError(
                "power_cycle: no solenoid channel or bridge port is mapped for "
                f"{ctx.device.get('id') or 'this device'} and the esptool fallback "
                f"cannot reset a {ctx.device.get('model') or 'non-Espressif'} board "
                "(esptool only speaks to Espressif ROMs) — map power control "
                "(solenoid_channel or power_control: bridge-port) "
                "(infra error, not a test verdict)"
            )
        if force_esptool and (channel is not None or bridge is not None):
            what = f"solenoid channel {channel}" if bridge is None else bridge.label
            ctx.log_line(
                f"power_cycle: reset via esptool (reset_via set); {what} "
                "left mapped — a native-USB board resets more reliably this way"
            )
        else:
            ctx.log_line(
                "WARNING: device has no solenoid_channel mapped; falling back to "
                "esptool soft reset (not a true power cycle)"
            )
        # The esptool reset needs the DUT's single CDC port, which a running serial
        # capture is holding — pause it for the reset, then resume to catch the
        # boot/checkin log (no-op when no capture is active, e.g. before stage 5).
        if ctx.pause_serial is not None:
            await ctx.pause_serial()
        try:
            await ctx.make_flasher("esptool").soft_reset()
        finally:
            if ctx.resume_serial is not None:
                await ctx.resume_serial()
        return

    if isinstance(bridge, UmHubPortPower):
        await _power_cycle_via_um_hub(stage, ctx, bridge)
        return
    if bridge is not None:
        await _power_cycle_via_bridge(stage, ctx, bridge)
        return
    assert channel is not None  # the esptool branch above took the no-channel case

    # off_s = the solenoid's long-press hold; unset = the host's off_hold_s (3.0 s).
    off_s = _opt_float(stage, "off_s")
    settle_s = float(stage.get("settle_s", 2.0))
    post_off_s = float(stage.get("post_off_s", 0.0))
    port = ctx.log_serial_port or ctx.flash_serial_port
    detect = bool(stage.get("await_enumeration", True)) and bool(port)
    hub = _solenoid(ctx)
    hold = _note_hold(ctx, hub, off_s)

    if not detect:
        ctx.log_line(
            f"power-cycle solenoid channel {channel} (OFF hold {hold}s, settle {settle_s}s; "
            "await_enumeration off: the OFF is not verified)"
        )
        try:
            await hub.power_cycle(int(channel), off_s=off_s, settle_s=settle_s)
        except SolenoidHubError as exc:
            raise StageError(f"power-cycle failed on channel {channel}: {exc}") from exc
        return

    gone_timeout = float(stage.get("disappear_timeout_s", 10.0))
    back_timeout = float(stage.get("reappear_timeout_s", 30.0))
    confirm_s = _absent_confirm_s(stage)
    ctx.log_line(
        f"power-cycle ch {channel}: watching {port} (OFF hold {hold}s; presence sampled "
        f"after the normalising presses; must stay gone {confirm_s:.0f}s)"
    )
    # The solenoid OFF must drop the DUT and keep it dropped. Otherwise the OFF
    # had no effect: back ON, fail as infra (require_power_drop: false only logs
    # it). Never a host wedge.
    try:
        verified = await hub.power_cycle(
            int(channel),
            off_s=off_s,
            post_off_s=post_off_s,
            present=_serial_node_probe(ctx, port),
            disappear_timeout_s=gone_timeout,
            absent_confirm_s=confirm_s,
            require_power_drop=_require_power_drop(stage, ctx),
            device=_dut_label(ctx),
            on_line=ctx.log_line,
        )
    except PowerOffIneffectiveError as exc:
        raise _ineffective(ctx, exc) from exc
    except SolenoidHubError as exc:
        raise StageError(f"power-cycle failed on channel {channel}: {exc}") from exc
    if verified:
        ctx.log_line(
            f"device disappeared after power-off and stayed gone {confirm_s:.0f}s "
            f"(within {gone_timeout:.0f}s)"
        )

    if await _await_serial_node(ctx, port, present=True, timeout_s=back_timeout):
        ctx.log_line(f"device re-enumerated after power-on (within {back_timeout:.0f}s)")
        await asyncio.sleep(settle_s)  # let the app finish coming up post-enumeration
    else:
        ctx.log_line(f"WARNING: device did not re-enumerate within {back_timeout:.0f}s of power-on")


async def _power_cycle_via_bridge(
    stage: dict[str, Any], ctx: BenchContext, bridge: BridgePortPower
) -> None:
    """``power_cycle`` through an esp-usbip-bridge hub port.

    Same detection-driven shape and defaults as the solenoid path (off 1 s,
    disappear ≤10 s, reappear ≤30 s, settle 2 s), but presence is the bridge's
    ``GET /api/usb/devices/{busid}`` (200/404) rather than ``test -e`` over SSH.
    When the DUT is attached to the controller over usbip its serial node only
    returns once the attachment is re-established (the firmware-bench attach
    keeper does that), so a known serial node is awaited as well.
    ``await_enumeration: false`` gives the plain timed cycle.
    """
    off_s = float(stage.get("off_s", 1.0)) + float(stage.get("post_off_s", 0.0))
    settle_s = float(stage.get("settle_s", 2.0))
    if not bool(stage.get("await_enumeration", True)):
        ctx.log_line(f"power-cycle {bridge.label} (off {off_s}s, settle {settle_s}s)")
        await _hub_power_cycle(ctx, bridge, off_s=off_s, settle_s=settle_s, verify=False)
        return
    back_timeout = float(stage.get("reappear_timeout_s", 30.0))
    try:
        back = await bridge.power_cycle(
            off_s=off_s,
            settle_s=0.0,
            disappear_timeout_s=float(stage.get("disappear_timeout_s", 10.0)),
            reappear_timeout_s=back_timeout,
            on_line=ctx.log_line,
            require_power_drop=_require_power_drop(stage, ctx),
            device=_dut_label(ctx),
        )
    except PowerOffIneffectiveError as exc:
        raise PowerControlIneffectiveError(str(exc)) from exc  # already in the log
    except EspBridgeError as exc:
        raise StageError(f"power-cycle failed on {bridge.label}: {exc}") from exc
    if not back:
        return
    port = ctx.log_serial_port or ctx.flash_serial_port
    if port:
        if await _await_serial_node(ctx, port, present=True, timeout_s=back_timeout):
            ctx.log_line(f"serial node {port} is back")
        else:
            ctx.log_line(
                f"WARNING: serial node {port} did not reappear within {back_timeout:.0f}s "
                "of the bridge re-enumerating the DUT (usbip re-attach?)"
            )
    if settle_s > 0:
        await asyncio.sleep(settle_s)


async def _power_cycle_via_um_hub(
    stage: dict[str, Any], ctx: BenchContext, hub: UmHubPortPower
) -> None:
    """``power_cycle`` through a Smart USB Hub port (``power_control: um-hub``).

    Same detection-driven shape and defaults as the solenoid path (off 1 s,
    disappear <=10 s, reappear <=30 s, settle 2 s): presence is the DUT's
    by-path serial node on its USB host. Each switch is verified by the hub's
    read-back (``enabled``), and power is always requested back on after a
    successful off. ``await_enumeration: false`` gives the plain timed cycle.
    """
    off_s = float(stage.get("off_s", 1.0)) + float(stage.get("post_off_s", 0.0))
    settle_s = float(stage.get("settle_s", 2.0))
    port = ctx.log_serial_port or ctx.flash_serial_port
    detect = bool(stage.get("await_enumeration", True)) and bool(port)

    ctx.log_line(f"power-cycle {hub.label} (off {off_s}s, settle {settle_s}s)")
    try:
        # A failed check raises (never read as "gone"); um-hub retries it.
        ok = await hub.power_cycle(
            off_s=off_s,
            settle_s=settle_s,
            present=_serial_node_probe(ctx, port) if detect else None,
            disappear_timeout_s=float(stage.get("disappear_timeout_s", 10.0)),
            reappear_timeout_s=float(stage.get("reappear_timeout_s", 30.0)),
            absent_confirm_s=_absent_confirm_s(stage),
            require_power_drop=_require_power_drop(stage, ctx),
            device=_dut_label(ctx),
        )
    except PowerOffIneffectiveError as exc:
        raise _ineffective(ctx, exc) from exc
    except UmHubError as exc:
        raise StageError(
            f"power-cycle failed on {hub.label}: {exc} (infra error, not a test verdict)"
        ) from exc
    if detect and not ok:
        ctx.log_line(f"WARNING: power-cycle on {hub.label} was not confirmed by {port}")


async def _stage_write_secrets_msc(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Drop ``secrets.json`` onto the DUT's MSC volume, pointing at protomq.

    Runs after flash + reboot (so the FAT volume has enumerated). The broker
    host/port default to the launched protomq's reported values; ``msc_filter``
    falls back to the DUT profile's filter on the context.

    ``secrets_extra`` (optional object) is deep-merged into ``secrets.json``
    beside the rendered fields, e.g. ``{"network_type_wifi":
    {"network_country": "GB"}}``. Credential and broker fields from the job's
    ``secrets`` / protomq always win; the extra values are never logged.
    """
    msc_filter = stage.get("msc_filter") or ctx.msc_filter
    extra = stage.get("secrets_extra")
    if extra is not None and not isinstance(extra, dict):
        raise StageError("write_secrets_msc: secrets_extra must be a JSON object")
    io_url = stage.get("io_url") or ctx.protomq_host
    io_port = stage.get("io_port") or ctx.protomq_port
    if not io_url or not io_port:
        raise StageError(
            "write_secrets_msc needs a broker host+port — launch protomq before "
            "this stage, or set io_url/io_port on the stage"
        )
    _require_wifi(stage, ctx, "write_secrets_msc")
    body = render_secrets_json(
        io_url=io_url,
        io_port=int(io_port),
        io_username=ctx.secrets.get("IO_USERNAME", ""),
        io_key=ctx.secrets.get("IO_KEY", ""),
        wifi_ssid=ctx.secrets.get("WIFI_SSID", ""),
        wifi_password=ctx.secrets.get("WIFI_PASSWORD", ""),
        extra=extra,
    )
    # Log only non-secret routing info (never credentials/wifi, never extra values).
    extra_note = f", extra keys={sorted(extra)}" if extra else ""
    ctx.log_line(
        f"write secrets.json → MSC (io_url={io_url}, io_port={io_port}, "
        f"filter={msc_filter!r}{extra_note})"
    )
    # The FAT MSC volume only enumerates a few seconds AFTER the app boots (it
    # mounts, checks the drive, then re-presents CDC+MSC), so the preceding
    # power-cycle's settle is rarely enough — wait for the volume to appear.
    attempts = int(stage.get("attempts", 8))
    settle_s = float(stage.get("settle_s", 3.0))
    for i in range(1, attempts + 1):
        try:
            await resolve_msc_device(ctx.dut_transport, msc_filter)
            break
        except MscError as exc:
            if i == attempts:
                raise StageError(
                    f"MSC volume for {msc_filter!r} never enumerated after {attempts} tries: {exc}"
                ) from exc
            ctx.log_line(
                f"waiting for MSC volume {msc_filter!r} to enumerate (attempt {i}/{attempts})"
            )
            await asyncio.sleep(settle_s)
    fname = stage.get("filename", "secrets.json")
    dev, mnt = await write_secrets_to_msc(
        ctx.dut_transport, msc_filter=msc_filter, secrets_json=body, filename=fname
    )
    ctx.log_line(f"{fname} written to {dev} ({mnt}); volume unmounted")


async def _stage_print_boot_log(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Print the board's boot log from its MSC volume, if/when it's stable.

    WipperSnapper writes ``wipper_boot_out.txt`` and CircuitPython writes
    ``boot_out.txt``; the default glob catches both regardless of the volume
    label (WIPPER / CIRCUITPY). Best-effort and never fatal: a board with no
    secrets reboots every ~30s (faster if it crashes) and only exposes its MSC
    after it has checked the drive, so the volume comes and goes — we retry a few
    times and, if it never settles, log that and carry on rather than fail the
    run. (Tune the globs/attempts per board in future runs.)
    """
    msc_filter = stage.get("msc_filter") or ctx.msc_filter
    if not msc_filter:
        ctx.log_line("print_boot_log: no msc_filter set; skipping")
        return
    if not stage.get("force"):
        from hil_controller.adapters.littlefs_secrets import ws_secrets_storage

        storage, why = ws_secrets_storage(ctx.device, ctx.esptool_chip)
        if storage == "littlefs":
            # ~26 s of retries on a drive that never appears delayed the check-in
            # watcher past a fast board's check-in (matrix job 76888327).
            ctx.log_line(f"print_boot_log: skipped, this board has no USB drive ({why})")
            return
    globs = tuple(stage.get("globs") or ("*boot_out.txt",))
    attempts = int(stage.get("attempts", 4))
    settle_s = float(stage.get("settle_s", 4.0))

    for i in range(1, attempts + 1):
        try:
            files = await read_msc_files(ctx.dut_transport, msc_filter=msc_filter, globs=globs)
        except MscError as exc:
            ctx.log_line(f"print_boot_log: drive not ready ({exc}); attempt {i}/{attempts}")
            await asyncio.sleep(settle_s)
            continue
        if files:
            for path, content in files.items():
                name = path.rsplit("/", 1)[-1]
                ctx.log_line(f"── boot log: {name} ──\n{content or '(empty)'}")
                if name == "wipper_boot_out.txt":  # not a stale CircuitPython boot_out.txt
                    _remember_boot_identity(ctx, content or "")
            return
        ctx.log_line(f"print_boot_log: no {list(globs)} on volume yet; attempt {i}/{attempts}")
        await asyncio.sleep(settle_s)
    ctx.log_line("print_boot_log: boot log unavailable (drive never stabilised); continuing")


#: Lines that only appear in the serial log when the ESP32 has actually reset —
#: ROM banner, a reset-reason line, a fresh app boot (WiFi re-scan / re-register),
#: or a bootloop header. Scanned only in serial content written *after* the
#: pixelWrite is fired, so a pre-inject boot never false-positives.
_SERIAL_REBOOT_MARKERS = re.compile(
    r"ESP-ROM:|rst:0x[0-9a-fA-F]|WipperSnapper found these WiFi networks|"
    r"invalid header|Registering hardware with WipperSnapper"
)


def _serial_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


async def _await_serial_marker(path: str, marker: re.Pattern[str], timeout_s: float) -> bool:
    """Poll the controller-local serial.log for *marker* (anywhere) until *timeout_s*.

    Used by the serial ``verify_checkin`` mode — the WS registration banner only
    prints on a fully-successful checkin, so matching it anywhere in the captured
    serial is a clean PASS signal; a reboot-looping (never-connects) device never
    prints it → timeout → FAIL.
    """
    if not path:
        return False
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with open(path, errors="ignore") as fh:
                if marker.search(fh.read()):
                    return True
        except OSError:
            pass
        await asyncio.sleep(0.5)
    return False


# --------------------------------------------------------------------------- #
# Board-rescue stages (see docs/notes/board-rescue.md)                        #
# --------------------------------------------------------------------------- #

#: Named poke sequences the ``serial_probe`` stage can send. ``enter`` wakes a
#: REPL prompt; ``ctrl_c`` interrupts running CircuitPython/MicroPython code
#: (prints ``KeyboardInterrupt`` + a fresh ``>>>``); ``ctrl_d`` soft-reboots a
#: REPL (reprints the full banner). Arbitrary bytes go via ``{"hex": "..."}``.
_PROBE_POKES: dict[str, bytes] = {
    "enter": b"\r\n",
    "ctrl_c": b"\x03",
    "ctrl_d": b"\x04",
}

#: Output fragments that mean "the board printed a boot banner" (vs a live
#: REPL or silence) — ESP ROM lines, UF2/CP/MP banners, generic loaders.
_PROBE_BOOT_NEEDLES = (
    "rst:",
    "boot:",
    "ESP-ROM",
    "configsip:",
    "entry ",
    "Boot ",
    "CIRCUITPY",
    "CircuitPython",
    "MicroPython",
    "WipperSnapper",
    "invalid header",
)


def resolve_probe_poke(poke: Any) -> tuple[str, bytes]:
    """Resolve one ``pokes`` entry to ``(label, bytes)``.

    Accepts a named sequence (``"enter"`` / ``"ctrl_c"`` / ``"ctrl_d"``) or
    ``{"hex": "0d0a"}`` for raw bytes. Raises :class:`StageError` otherwise.
    """
    if isinstance(poke, str):
        data = _PROBE_POKES.get(poke)
        if data is None:
            raise StageError(
                f"serial_probe: unknown poke {poke!r} (named pokes: {sorted(_PROBE_POKES)}; "
                'or pass {"hex": "..."})'
            )
        return poke, data
    if isinstance(poke, dict) and poke.get("hex"):
        raw = str(poke["hex"]).replace(" ", "").replace("_", "")
        try:
            data = bytes.fromhex(raw)
        except ValueError as exc:
            raise StageError(f"serial_probe: bad hex poke {poke['hex']!r}: {exc}") from exc
        return f"hex:{data.hex()}", data
    raise StageError(
        f'serial_probe: each poke must be a name or {{"hex": "..."}} (got {poke!r})'
    )


def classify_probe_transcript(text: str) -> str:
    """Classify a serial-probe capture into a coarse board state.

    One of ``circuitpython_repl`` (a ``>>>`` prompt answered),
    ``circuitpython_safe_mode``, ``micropython_repl``, ``boot_banner_detected``
    (banner but no prompt), ``silent`` (nothing came back), or ``other``.
    Pure + top-level so it's directly unit-testable.
    """
    t = text or ""
    low = t.lower()
    if not t.strip():
        return "silent"
    if "safe mode" in low:
        return "circuitpython_safe_mode"
    if ">>>" in t:
        if "micropython" in low and "circuitpython" not in low:
            return "micropython_repl"
        return "circuitpython_repl"
    if any(n in t for n in _PROBE_BOOT_NEEDLES) or classify_boot_state(t)["state"] != "unknown":
        return "boot_banner_detected"
    return "other"


def _read_serial_since(path: str, offset: int) -> str:
    """Text appended to the controller-local serial.log after byte *offset*."""
    if not path:
        return ""
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


async def _require_serial_port(
    stage: dict[str, Any], ctx: BenchContext, stype: str, port: str
) -> None:
    """Fail a rescue stage fast when its serial port is unset or absent.

    Mirrors the chip-aware fail-fast in ``power_cycle``: a target with an
    empty or never-enumerated port must raise immediately instead of letting
    esptool spin through its connect retries for minutes. ONE existence check
    (``test -e`` over SSH) decides. ``require_port: false`` skips the
    existence check only (e.g. an RP2040 already sitting in BOOTSEL exposes
    no CDC node, so picotool work on it is legitimate with the node absent);
    a stage with no port configured at all always fails.
    """
    host = ctx.device.get("hub_host_id") or ctx.device.get("host_id") or "the DUT host"
    if not port:
        raise StageError(
            f"{stype}: no serial port configured for device "
            f"{ctx.device.get('id') or '(unknown)'} (infra error, not a test verdict)"
        )
    if bool(stage.get("require_port", True)) and not await _serial_node_present(ctx, port):
        raise StageError(
            f"{stype}: serial port {port} not present on host {host} — failing fast "
            "instead of retrying (set require_port: false to skip the check; "
            "infra error, not a test verdict)"
        )


async def _stage_serial_probe(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Poke the DUT's console and classify what (if anything) answers.

    Non-destructive by default: sends the configured ``pokes`` (enter / ctrl_c /
    ctrl_d / raw hex) to the log serial port — pausing the running serial
    capture around each write so the writer and the capture's socat never fight
    over the tty — then captures for ``capture_s`` and classifies the new
    serial output (REPL prompt / safe mode / boot banner / silent). The probe
    transcript is appended to the ``serial-probe.log`` job asset and recorded
    (with classification + byte count) in the flash.log transcript. Optional
    ``expect`` regexes make it an assertion: StageError when none match.

    Params: ``pokes`` (default ``["enter"]``), ``settle_s`` (1, between pokes),
    ``capture_s`` (5, after the last poke), ``serial_baud`` (115200),
    ``expect`` (list of regexes), ``rts`` (true/false to force RTS).
    """
    port = ctx.log_serial_port or ctx.flash_serial_port
    await _require_serial_port(stage, ctx, "serial_probe", port)
    # Make sure capture is running so the responses land in serial.log (no-op
    # when the start_serial_log stage already attached it).
    if ctx.start_serial is not None:
        await ctx.start_serial()
    if not ctx.serial_log_path:
        ctx.log_line(
            "serial_probe: WARNING no serial capture log bound — responses cannot be read back"
        )
    pokes_opt = stage.get("pokes") or ["enter"]
    if not isinstance(pokes_opt, list):
        raise StageError("serial_probe: 'pokes' must be a list")
    pokes = [resolve_probe_poke(p) for p in pokes_opt]
    settle_s = float(stage.get("settle_s", 1.0))
    capture_s = float(stage.get("capture_s", 5.0))
    baud = int(stage.get("serial_baud", 115200))
    rts_opt = stage.get("rts")
    rts = None if rts_opt is None else bool(rts_opt)
    start_offset = _serial_size(ctx.serial_log_path) if ctx.serial_log_path else 0

    for label, data in pokes:
        ctx.log_line(f"serial_probe: poke {label} ({len(data)} byte(s)) → {port}")
        # pause capture → write → resume, so socat and the writer never share
        # the port (same discipline as the esptool soft-reset path).
        if ctx.pause_serial is not None:
            await ctx.pause_serial()
        try:
            try:
                await write_serial_bytes(ctx.dut_transport, port, data, baud=baud, rts=rts)
            except SerialWriteError as exc:
                raise StageError(f"serial_probe: {exc}") from exc
        finally:
            if ctx.resume_serial is not None:
                await ctx.resume_serial()
        if settle_s > 0:
            await asyncio.sleep(settle_s)
    if capture_s > 0:
        ctx.log_line(f"serial_probe: capturing for {capture_s:g}s")
        await asyncio.sleep(capture_s)

    text = _read_serial_since(ctx.serial_log_path, start_offset)
    classification = classify_probe_transcript(text)
    nbytes = len(text.encode("utf-8", errors="replace"))
    poke_names = ",".join(label for label, _ in pokes)
    ctx.transcript.append(
        {
            "at": _now_iso(),
            "cmd": f"[serial_probe pokes={poke_names}]",
            "exit": 0,
            "stdout": text,
            "stderr": "",
            "classification": classification,
            "bytes": nbytes,
        }
    )
    if ctx.probe_log_path:
        try:
            with open(ctx.probe_log_path, "a", encoding="utf-8") as fh:
                fh.write(
                    f"===== serial_probe [{_now_iso()}] pokes={poke_names} "
                    f"classification={classification} bytes={nbytes} =====\n{text}\n"
                )
        except OSError as exc:
            ctx.log_line(f"serial_probe: WARNING probe asset write failed: {exc}")
    ctx.log_line(
        f"SERIAL_PROBE_VERDICT classification={classification} bytes={nbytes} "
        f"pokes={len(pokes)}"
    )
    expect = stage.get("expect")
    if expect:
        patterns = [str(p) for p in (expect if isinstance(expect, list) else [expect])]
        matched = [p for p in patterns if re.search(p, text)]
        if matched:
            ctx.log_line(f"serial_probe: expect matched {matched}")
        else:
            raise StageError(
                f"serial_probe: none of the expected patterns matched {patterns} "
                f"(classification={classification}, {nbytes} bytes captured)"
            )


async def _bootsel_via_touch(stage: dict[str, Any], ctx: BenchContext, label: str) -> None:
    """BOOTSEL entry for an RP2 with no BOOTSEL solenoid: a 1200-baud touch.

    arduino-pico (and CircuitPython/TinyUSB) apps reboot into the BOOTSEL ROM on
    a 1200-baud open of their CDC port. No power is switched. The CDC node
    vanishes afterwards, so the touch sets ``ctx.bootsel_via_touch`` and the
    following ``picotool_rescue`` skips its port pre-check. ``touch_settle_s``
    (default 3.0) is the wait for the BOOTSEL USB device to enumerate.
    """
    if not ctx.flash_serial_port:
        raise StageError(
            f"{label}: device {ctx.device.get('id') or '(unknown)'} has no "
            "bootsel_channel mapping and no serial port for a 1200-baud touch — wire "
            "its BOOTSEL press to a bank-B solenoid channel and set "
            "devices.bootsel_channel (infra error, not a test verdict)"
        )
    settle = float(stage.get("touch_settle_s", 3.0))
    ctx.log_line(
        f"{label}: no bootsel_channel — 1200-baud touch on {ctx.flash_serial_port} "
        f"to reboot into BOOTSEL (settle {settle:g}s, no power switched)"
    )
    flasher = ctx.make_flasher("esptool")  # the touch is a serial op, esptool owns the port
    await flasher.bootloader_touch_1200(settle_s=settle)
    ctx.bootsel_via_touch = True


async def _stage_enter_bootsel(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Cold-boot an RP2040/RP2350 into its BOOTSEL ROM via the solenoid bench.

    Holds the device's BOOTSEL press solenoid (bank B, ``bootsel_channel``),
    power-cycles its bank-A ``solenoid_channel`` so the chip boots with BOOTSEL
    held, then releases — honouring ``bootsel_inverted`` polarity. The same
    shared :meth:`SolenoidHubAdapter.bootsel_entry` backs the web UI's BOOTSEL
    button. Stage opts override the device record: ``bootsel_channel``,
    ``solenoid_channel``, ``bootsel_inverted``, ``off_s`` (1.0), ``settle_s`` (1.5).

    With no ``bootsel_channel`` mapped, the entry falls back to a 1200-baud
    touch on the CDC port (see :func:`_bootsel_via_touch`; issue #20).
    """
    bootsel_ch = stage.get("bootsel_channel", ctx.device.get("bootsel_channel"))
    power_ch = stage.get("solenoid_channel", ctx.device.get("solenoid_channel"))
    if bootsel_ch is None:
        await _bootsel_via_touch(stage, ctx, "enter_bootsel")
        return
    if power_ch is not None and int(power_ch) in ctx.hub_feed_channels:
        raise StageError(
            f"enter_bootsel: solenoid ch {power_ch} feeds a whole hub on this host and is "
            "never switched; BOOTSEL entry by power-cycle is not possible (infra error, "
            "not a test verdict)"
        )
    if power_ch is None:
        raise StageError(
            f"enter_bootsel: device {ctx.device.get('id') or '(unknown)'} has no "
            "solenoid_channel to power-cycle while BOOTSEL is held"
        )
    inverted = bool(stage.get("bootsel_inverted", ctx.device.get("bootsel_inverted") or False))
    hub = _solenoid(ctx)
    ctx.log_line(
        f"enter_bootsel: hold ch {bootsel_ch}{' (inverted)' if inverted else ''}, "
        f"power-cycle ch {power_ch}"
    )
    try:
        await hub.bootsel_entry(
            power_channel=int(power_ch),
            bootsel_channel=int(bootsel_ch),
            inverted=inverted,
            off_s=_opt_float(stage, "off_s"),
            settle_s=float(stage.get("settle_s", 1.5)),
            **_power_drop_kwargs(stage, ctx),
        )
    except PowerOffIneffectiveError as exc:
        raise _ineffective(ctx, exc) from exc
    except (SolenoidHubError, ValueError) as exc:
        raise StageError(f"enter_bootsel failed: {exc}") from exc
    ctx.log_line(
        "enter_bootsel: cold-booted with BOOTSEL held — expect the BOOTSEL USB "
        "device / RPI-RP2 drive to enumerate"
    )


_PICOTOOL_RESCUE_ACTIONS = ("info", "reboot_bootsel", "load", "erase", "reboot")
#: Actions that may retry once via the solenoid BOOTSEL entry when picotool
#: reports no BOOTSEL-mode device (``bootsel_fallback``, default true).
_PICOTOOL_FALLBACK_ACTIONS = ("load", "info")


async def _stage_picotool_rescue(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Drive ``picotool`` against an RP2040/RP2350 DUT (rescue verbs).

    ``action``: ``info`` (``picotool info -a``, parsed into the verdict),
    ``reboot_bootsel`` (``reboot -f -u`` — force a running app into BOOTSEL),
    ``load`` (``load -v -x`` of the staged firmware), ``erase``, ``reboot``.

    For ``load``/``info``, when picotool fails because no BOOTSEL-mode device is
    present, the stage runs the ``enter_bootsel`` sequence (solenoid press when a
    ``bootsel_channel`` is mapped, else a 1200-baud touch) and retries once
    (disable with ``bootsel_fallback: false``). After a touch the serial-port
    pre-check is skipped unless ``require_port`` is set explicitly. picotool must
    be installed on the bench host.
    """
    action = str(stage.get("action") or "info")
    if action not in _PICOTOOL_RESCUE_ACTIONS:
        raise StageError(
            f"picotool_rescue: unknown action {action!r} "
            f"(expected one of {list(_PICOTOOL_RESCUE_ACTIONS)})"
        )
    # Fail fast on an unset/absent port (one test -e) rather than spinning.
    # NOTE: a board already in BOOTSEL exposes no CDC node — pass
    # require_port: false for that case (picotool finds it over raw USB).
    precheck = stage
    if ctx.bootsel_via_touch and "require_port" not in stage:
        # After a 1200-baud touch the RP2 sits in BOOTSEL with no CDC node.
        precheck = {**stage, "require_port": False}
    await _require_serial_port(precheck, ctx, "picotool_rescue", ctx.flash_serial_port)
    flasher = ctx.make_flasher("picotool")

    async def _do() -> str:
        if action == "info":
            return str(await flasher.info())
        if action == "reboot_bootsel":
            await flasher.reboot_bootsel()
            return ""
        if action == "reboot":
            await flasher.reboot_app()
            return ""
        if action == "erase":
            await flasher.erase()
            return ""
        result = await flasher.flash(ctx.stage_artifact(stage))  # load -v -x
        return str(result.raw_stdout)

    ctx.log_line(f"picotool_rescue: {action}")
    try:
        out = await _do()
    except FlasherToolFailed as exc:
        blob = (exc.stdout or "") + "\n" + (exc.stderr or "")
        has_solenoid = ctx.device.get("bootsel_channel") is not None
        can_fallback = (
            bool(stage.get("bootsel_fallback", True))
            and action in _PICOTOOL_FALLBACK_ACTIONS
            and needs_bootsel(blob)
            and (has_solenoid or bool(ctx.flash_serial_port))
        )
        if not can_fallback:
            raise StageError(f"picotool_rescue {action} failed: {exc}") from exc
        ctx.log_line(
            "picotool_rescue: no BOOTSEL-mode device found — entering BOOTSEL via "
            + ("the solenoid press" if has_solenoid else "a 1200-baud touch")
            + " and retrying once"
        )
        await _stage_enter_bootsel(stage, ctx)
        # Give the BOOTSEL USB device a moment to enumerate before the retry.
        await asyncio.sleep(float(stage.get("bootsel_settle_s", 3.0)))
        try:
            out = await _do()
        except FlasherError as exc2:
            raise StageError(
                f"picotool_rescue {action} failed even after BOOTSEL entry: {exc2}"
            ) from exc2
    except FlasherError as exc:
        raise StageError(f"picotool_rescue {action} failed: {exc}") from exc

    if action == "info":
        parsed = parse_picotool_info(out)
        ctx.transcript.append(
            {
                "at": _now_iso(),
                "cmd": "[picotool_rescue info]",
                "exit": 0,
                "stdout": out,
                "stderr": "",
                "picotool": parsed,
            }
        )
        ctx.log_line(
            f"PICOTOOL_VERDICT action=info ok=true family={parsed['family']} "
            f"flash_k={parsed['flash_k']} program={parsed['program']}"
        )
    else:
        ctx.log_line(f"PICOTOOL_VERDICT action={action} ok=true")


_ESPTOOL_RESCUE_ACTIONS = ("chip_id", "flash_id", "read_mac", "erase_flash", "write")
#: Stage-level allow-lists for the optional ``before``/``after`` pass-throughs.
#: When an opt is ABSENT the flag is not emitted at all, so esptool's own
#: defaults apply (``default_reset`` entry / ``hard_reset`` exit).
_ESPTOOL_RESCUE_BEFORE = ("default_reset", "usb_reset", "no_reset", "no_reset_no_sync")
_ESPTOOL_RESCUE_AFTER = ("hard_reset", "soft_reset", "no_reset", "no_reset_stub",
                         "watchdog_reset")


async def _stage_esptool_rescue(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Thin esptool rescue orchestration over the existing download-mode machinery.

    First gets the chip into the ROM download loader via the full
    ``enter_bootloader`` detect→rectify ladder (1200-touch → USB-JTAG reset →
    hub power-cycle recovery; skip with ``enter_download: false``), then runs
    ``action``: ``chip_id``, ``flash_id`` (the canonical cheap
    aliveness/identity probe), ``read_mac``, ``erase_flash``, or ``write`` (the
    staged firmware at ``address``, default 0x0 — reuses the flash stage's
    retry + hub-power recovery).

    ``before`` / ``after`` are optional pass-throughs; when absent the flag is
    **not emitted**, so esptool's own defaults apply. Semantics:

    * ``before`` default (absent) → esptool's DTR/RTS ``default_reset`` entry —
      right for UART-bridge wiring (an external USB-UART adapter driving
      EN/IO0); pair with ``enter_download: false`` when esptool should do the
      entry itself. ``usb_reset`` for native-USB-connected chips.
      ``no_reset`` targets a board already sitting in the bootloader — pair it
      with a prior stage's ``after: no_reset`` to chain operations without
      bouncing the chip.
    * ``after: watchdog_reset`` restarts the app via the RTC watchdog where an
      RTS-style ``hard_reset`` is unavailable (EN not wired) or would drop a
      native-USB port; ``no_reset`` keeps the chip in the ROM for the next
      stage; otherwise add a ``power_cycle`` stage after a write to boot the
      result.
    """
    action = str(stage.get("action") or "chip_id")
    if action not in _ESPTOOL_RESCUE_ACTIONS:
        raise StageError(
            f"esptool_rescue: unknown action {action!r} "
            f"(expected one of {list(_ESPTOOL_RESCUE_ACTIONS)})"
        )
    before = stage.get("before")
    if before is not None and before not in _ESPTOOL_RESCUE_BEFORE:
        raise StageError(
            f"esptool_rescue: invalid before {before!r} "
            f"(expected one of {list(_ESPTOOL_RESCUE_BEFORE)}, or omit it for "
            "esptool's own default)"
        )
    after = stage.get("after")
    if after is not None and after not in _ESPTOOL_RESCUE_AFTER:
        raise StageError(
            f"esptool_rescue: invalid after {after!r} "
            f"(expected one of {list(_ESPTOOL_RESCUE_AFTER)}, or omit it for "
            "esptool's own default)"
        )
    # Fail fast on an unset/absent flash port (one test -e) — esptool would
    # otherwise retry its connect for minutes against a node that isn't there.
    await _require_serial_port(stage, ctx, "esptool_rescue", ctx.flash_serial_port)
    if stage.get("enter_download", True):
        enter = {k: v for k, v in stage.items() if k != "flasher"}
        enter["type"] = "enter_bootloader"
        await _stage_enter_bootloader(enter, ctx)

    if action in ("erase_flash", "write"):
        await _ensure_board_identity({**stage, "type": "esptool_rescue"}, ctx)
    flasher = ctx.make_flasher("esptool")
    ctx.log_line(f"esptool_rescue: {action}" + _reset_flags({"before": before, "after": after}))
    try:
        if action == "chip_id":
            out = await _retry_step(
                ctx, stage, label="chip_id",
                do=lambda: flasher.chip_id(before=before, after=after),
            )
            family, mac = parse_chip_family(out), parse_mac(out)
            ctx.transcript.append(
                {
                    "at": _now_iso(),
                    "cmd": "[esptool_rescue chip_id]",
                    "exit": 0,
                    "stdout": out,
                    "stderr": "",
                    "esptool": {"family": family, "mac": mac},
                }
            )
            ctx.log_line(f"ESPTOOL_RESCUE_VERDICT action=chip_id ok=true chip={family} mac={mac}")
        elif action == "read_mac":
            out = await _retry_step(
                ctx, stage, label="read_mac",
                do=lambda: flasher.read_mac(before=before, after=after),
            )
            mac = parse_mac(out)
            ctx.transcript.append(
                {
                    "at": _now_iso(),
                    "cmd": "[esptool_rescue read_mac]",
                    "exit": 0,
                    "stdout": out,
                    "stderr": "",
                    "esptool": {"mac": mac},
                }
            )
            ctx.log_line(f"ESPTOOL_RESCUE_VERDICT action=read_mac ok=true mac={mac}")
        elif action == "flash_id":
            out = await _retry_step(
                ctx, stage, label="flash_id",
                do=lambda: flasher.flash_id(before=before, after=after),
            )
            family, mac = parse_chip_family(out), parse_mac(out)
            flash_bytes = parse_flash_size_bytes(out)
            if flash_bytes:
                ctx.chip_flash_bytes = flash_bytes
            ctx.transcript.append(
                {
                    "at": _now_iso(),
                    "cmd": "[esptool_rescue flash_id]",
                    "exit": 0,
                    "stdout": out,
                    "stderr": "",
                    "esptool": {"family": family, "mac": mac, "flash_bytes": flash_bytes},
                }
            )
            flash_mb = f"{flash_bytes // (1024 * 1024)}MB" if flash_bytes else None
            ctx.log_line(
                f"ESPTOOL_RESCUE_VERDICT action=flash_id ok=true chip={family} "
                f"mac={mac} flash={flash_mb}"
            )
        elif action == "erase_flash":
            ctx.dut_disturbed = "erase"

            async def _erase() -> None:
                try:
                    text = await flasher.erase_with_output(before=before, after=after)
                except FlasherError as exc:
                    _deferred_identity_on_failure(ctx, exc)
                    raise
                _settle_deferred_identity(stage, ctx, text)

            await _retry_step(ctx, stage, label="erase_flash", do=_erase)
            ctx.log_line("ESPTOOL_RESCUE_VERDICT action=erase_flash ok=true")
        else:  # write
            sub = {**stage, "type": "flash", "flasher": "esptool"}
            sub.pop("before", None)
            sub.pop("after", None)
            if before is not None:
                sub["before"] = before
            if after is not None:
                sub["after"] = after
            if "offset" not in sub:
                sub["offset"] = stage.get("address", "0x0")
            await _stage_flash(sub, ctx)
            ctx.log_line(
                f"ESPTOOL_RESCUE_VERDICT action=write ok=true offset={sub['offset']}"
            )
    except FlasherError as exc:
        raise StageError(f"esptool_rescue {action} failed: {exc}") from exc


_BOSSAC_RESCUE_ACTIONS = ("info", "erase", "write")


async def _stage_bossac_rescue(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Drive ``bossac`` against a SAM (SAMD21/SAMD51) DUT (rescue verbs).

    ``action``: ``info`` (``bossac -i``, SAM device parsed into the verdict),
    ``erase`` (``-e`` above the app offset — the bootloader region is never
    touched), ``write`` (the staged firmware via the combined
    ``-e -w -v [-b -R] --offset=<app>`` call; ``reset: false`` drops ``-b -R``
    so the board stays in SAM-BA for chained operations).

    ``bootloader_entry``: ``auto`` (default) reuses the existing SAM
    1200-baud-touch entry ladder (:func:`_enter_bootloader_sam` — no-op when
    the board already answers ``bossac -i``, hub power-cycle recovery when the
    touch never lands); ``skip`` assumes the board is already in SAM-BA.
    """
    action = str(stage.get("action") or "info")
    if action not in _BOSSAC_RESCUE_ACTIONS:
        raise StageError(
            f"bossac_rescue: unknown action {action!r} "
            f"(expected one of {list(_BOSSAC_RESCUE_ACTIONS)})"
        )
    entry = str(stage.get("bootloader_entry", "auto"))
    if entry not in ("auto", "skip"):
        raise StageError(
            f"bossac_rescue: bootloader_entry must be 'auto' or 'skip' (got {entry!r})"
        )
    # Fail fast on an unset/absent port (one test -e) — same discipline as the
    # other rescue stages.
    await _require_serial_port(stage, ctx, "bossac_rescue", ctx.flash_serial_port)
    if entry == "auto":
        # Reuses the SAM path: returns immediately when bossac -i already
        # answers, else 1200-touch hammer (+ hub power-cycle recovery).
        await _enter_bootloader_sam({**stage, "flasher": "bossac"}, ctx)

    flasher = ctx.make_flasher("bossac")
    ctx.log_line(f"bossac_rescue: {action}")
    try:
        if action == "info":
            info = await flasher.probe()
            out = (info.raw or {}).get("info", "")
            device = parse_bossac_device(out) or info.family
            ctx.transcript.append(
                {
                    "at": _now_iso(),
                    "cmd": "[bossac_rescue info]",
                    "exit": 0,
                    "stdout": out,
                    "stderr": "",
                    "bossac": {"device": device},
                }
            )
            ctx.log_line(f"BOSSAC_VERDICT action=info ok=true device={device}")
        elif action == "erase":
            await flasher.erase()
            ctx.log_line("BOSSAC_VERDICT action=erase ok=true")
        else:  # write
            artifact = ctx.stage_artifact(stage)
            reset = bool(stage.get("reset", True))
            result = await flasher.flash(artifact, reset=reset)
            ctx.log_line(
                f"BOSSAC_VERDICT action=write ok=true bytes={result.bytes_written} "
                f"reset={str(reset).lower()}"
            )
    except FlasherError as exc:
        raise StageError(f"bossac_rescue {action} failed: {exc}") from exc


async def _await_serial_reboot(path: str, start_offset: int, timeout_s: float) -> bool:
    """Poll the controller-local serial.log for a reset banner past *start_offset*."""
    if not path:
        return False
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with open(path, errors="ignore") as fh:
                fh.seek(start_offset)
                if _SERIAL_REBOOT_MARKERS.search(fh.read()):
                    return True
        except OSError:
            pass
        await asyncio.sleep(0.5)
    return False


async def _detect_reboot(
    injector: WsSignalInjector,
    uid: str,
    *,
    serial_path: str,
    serial_offset: int,
    timeout_s: float,
) -> tuple[bool, str]:
    """Race two reboot signals; return (rebooted, how) as soon as either fires.

    A crash resets the chip within ~1-2s (visible in serial immediately), but the
    device cannot re-checkin over MQTT until it reconnects WiFi+broker (often
    15-40s). Watching only MQTT with a short window misreports a real crash as
    "survived" — so we also watch the serial reset banner and take whichever
    proves a reboot first.
    """
    mqtt = asyncio.create_task(injector.observe_reboot(uid, timeout=timeout_s))
    serial = asyncio.create_task(_await_serial_reboot(serial_path, serial_offset, timeout_s))
    pending = {mqtt, serial}
    rebooted, how = False, "neither (survived)"
    try:
        while pending and not rebooted:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                try:
                    res = bool(t.result())
                except Exception:  # noqa: BLE001
                    res = False
                if res:
                    rebooted = True
                    how = "serial reset banner" if t is serial else "MQTT re-checkin"
    finally:
        for t in (mqtt, serial):
            if not t.done():
                t.cancel()
        await asyncio.gather(mqtt, serial, return_exceptions=True)
    return rebooted, how


async def _stage_inject_pixelwrite(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Inject a v1 ``pixelWrite`` at the checked-in DUT; record crash-vs-graceful.

    Drives the pixelWrite-to-uninitialised-strand regression through protomq:
    wait for the device to check in, fire ``signal.v1.PixelsRequest{ pixelWrite
    pin="D0", colour=200 }`` via ``POST /api/echo`` (the broker publishes it to
    ``<user>/wprsnpr/<uid>/signals/broker/pixel``), then watch MQTT for a fresh
    re-checkin — a reboot means the firmware CRASHED (release 1.0.0-beta.127);
    silence means it handled it gracefully (the #927 fix, beta.129+).

    The stage does NOT pass/fail on the reboot itself (the crash build is
    *expected* to reboot) — it logs a machine-greppable ``PIXELWRITE_VERDICT``
    line and records the exact injection in the transcript; the harness compares
    the two firmware builds. Requires protomq up (run ``launch_protomq`` first)
    and the DUT booted with secrets pointing at it.
    """
    if not ctx.protomq_host or not ctx.protomq_port:
        raise StageError(
            "inject_pixelwrite needs protomq running (launch_protomq before this stage)"
        )
    pin = str(stage.get("pin", "D0"))
    color = int(stage.get("color", 200))
    io_user = _job_io_user(ctx)
    api_url = stage.get("protomq_api_url") or getattr(ctx, "protomq_api_url", "") or None
    injector = WsSignalInjector(
        broker_host=ctx.protomq_host,
        mqtt_port=ctx.protomq_port,
        api_url=api_url,
        io_username=io_user,
        **_checkin_watch_kwargs(ctx, stage, "inject_pixelwrite"),
    )
    checkin_timeout = float(stage.get("checkin_timeout_s", 120.0))
    observe_s = float(stage.get("observe_s", 30.0))
    ctx.log_line(
        f"inject_pixelwrite: waiting ≤{checkin_timeout:.0f}s for DUT checkin on {io_user}/wprsnpr/#"
    )
    try:
        uid = await injector.wait_for_checkin(timeout=checkin_timeout)
    except WsInjectError as exc:
        raise StageError(f"inject_pixelwrite: cannot observe checkin ({exc})") from exc
    if not uid:
        raise StageError(
            f"inject_pixelwrite: no DUT checkin on {io_user}/wprsnpr/# within {checkin_timeout:.0f}s "  # noqa: E501
            "(device booted with secrets pointing at protomq?)"
        )
    ctx.log_line(
        f"inject_pixelwrite: device checked in (uid={uid}); firing v1 pixelWrite pin={pin} colour={color}"  # noqa: E501
    )
    # Mark the serial.log position *before* firing so the reboot watcher only
    # scans crash output, never the pre-inject boot.
    serial_path = getattr(ctx, "serial_log_path", "") or ""
    serial_offset = _serial_size(serial_path)
    rec = await injector.fire_pixel_write(uid, pin=pin, color=color)
    ctx.log_line(
        f"$ POST {injector.api_url}/api/echo  topic={rec['topic']}  payload={rec['payload_hex']}"
    )
    ctx.transcript.append(
        {
            "at": _now_iso(),
            "cmd": f"protomq echo → {rec['topic']}",
            "exit": 0,
            "stdout": f"payload(hex)={rec['payload_hex']}\nresponse={rec['echo_response']}",
            "stderr": "",
        }
    )
    rebooted, how = await _detect_reboot(
        injector, uid, serial_path=serial_path, serial_offset=serial_offset, timeout_s=observe_s
    )
    verdict = "REBOOTED (crash)" if rebooted else "SURVIVED (graceful)"
    ctx.log_line(
        f"inject_pixelwrite: after pixelWrite the device {verdict} "
        f"(via {how}, watched ≤{observe_s:.0f}s)"
    )
    # Machine-greppable verdict for the CI/harness to assert on.
    ctx.log_line(
        f"PIXELWRITE_VERDICT rebooted={'true' if rebooted else 'false'} pin={pin} color={color} uid={uid}"  # noqa: E501
    )
    ctx.pixelwrite_rebooted = rebooted  # type: ignore[attr-defined]


async def _stage_inject_i2c_probe(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Drive a v2 I2C bus scan + per-mux-channel probe at the checked-in DUT.

    Proves the muxed-sensor read end-to-end over protomq: wait for the DUT to
    check in, ``Probe`` the initial bus, register the TCA9548A (``Add``
    ``pca9548``), then probe each requested mux channel. The initial scan
    does not reset a powered mux: it can include devices behind a channel
    retained from an earlier job. Explicit channel probes select that channel
    in the v2 firmware (``SelectMuxChannel``). Logs a
    machine-greppable ``I2C_PROBE_VERDICT scan=<chN|bus> status=ok found=[0x..]`` per scan.

    Stage params: ``channels`` (list, default ``[0, 1]``), ``mux_address`` (int,
    default ``0x77``), ``pin_scl``/``pin_sda`` (string pin names for current api-v2,
    integer GPIOs for legacy firmware; QT Py S3 STEMMA = "D40"/"D41"),
    ``scan_bus`` (bool, default true — scan the initial bus with mux state retained),
    ``checkin_timeout_s``, ``observe_s``. Requires protomq up + secrets pointing
    at it.
    """
    if not ctx.protomq_host or not ctx.protomq_port:
        raise StageError(
            "inject_i2c_probe needs protomq running (launch_protomq before this stage)"
        )
    channels = [int(c) for c in stage.get("channels", [0, 1])]
    mux_address = int(stage.get("mux_address", 0x77))
    pin_scl = stage.get("pin_scl", 40)
    pin_sda = stage.get("pin_sda", 41)
    scan_bus = bool(stage.get("scan_bus", True))
    checkin_timeout = float(stage.get("checkin_timeout_s", 150.0))
    observe_s = float(stage.get("observe_s", 15.0))
    io_user = _job_io_user(ctx)
    api_url = stage.get("protomq_api_url") or getattr(ctx, "protomq_api_url", "") or None
    injector = WsI2cProbeInjector(
        broker_host=ctx.protomq_host,
        mqtt_port=ctx.protomq_port,
        api_url=api_url,
        io_username=io_user,
        **_checkin_watch_kwargs(ctx, stage, "inject_i2c_probe"),
    )
    ctx.log_line(
        f"inject_i2c_probe: waiting ≤{checkin_timeout:.0f}s for DUT checkin on {io_user}/ws-d2b/#"
    )
    try:
        uid = await injector.wait_for_checkin(timeout=checkin_timeout)
    except WsI2cInjectError as exc:
        raise StageError(f"inject_i2c_probe: cannot observe checkin ({exc})") from exc
    if not uid:
        raise StageError(
            f"inject_i2c_probe: no DUT checkin on {io_user}/ws-d2b/# within {checkin_timeout:.0f}s "
            "(device booted with secrets pointing at protomq?)"
        )
    ctx.protomq_uid = uid
    ctx.log_line(f"inject_i2c_probe: device checked in (uid={uid})")
    results: dict[str, list[int]] = {}
    missing_replies: list[str] = []

    def _record(label: str, rec: dict[str, Any]) -> None:
        found = rec["found"]
        results[label] = found
        hexs = " ".join(f"0x{a:02x}" for a in found) or "(none)"
        # A verdict must be unambiguous: only report found/empty when the device
        # actually replied. no_reply means the probe got no Probed back (a
        # capture/transport miss) — NOT an empty bus.
        got_reply = rec.get("got_reply", True)
        if not got_reply:
            missing_replies.append(label)
        status = "ok" if got_reply else "NO_REPLY"
        ctx.log_line(
            f"I2C_PROBE_VERDICT scan={label} status={status} found=[{hexs}] uid={uid}"
        )
        ctx.transcript.append(
            {
                "at": _now_iso(),
                "cmd": f"protomq echo → i2c Probe ({label})",
                "exit": 0 if got_reply else 1,
                "stdout": (
                    f"status={status} found=[{hexs}]\n"
                    f"payload(hex)={rec['payload_hex']}\nraw={rec['raw']}"
                ),
                "stderr": "" if got_reply else "no Probed reply received after retries",
            }
        )

    # 1) Initial bus scan; a powered mux may retain a previously selected channel.
    if scan_bus:
        ctx.log_line("inject_i2c_probe: scanning initial bus (existing mux state retained)")
        rec = await injector.probe(
            uid, pin_scl=pin_scl, pin_sda=pin_sda, mux_address=0, observe_s=observe_s
        )
        _record("bus", rec)

    # 2) register the mux (required before any channel probe).
    ctx.log_line(f"inject_i2c_probe: registering pca9548 @ 0x{mux_address:02x}")
    add = await injector.add_mux(uid, mux_address=mux_address, pin_scl=pin_scl, pin_sda=pin_sda)
    ctx.log_line(f"$ POST {injector.api_url}/api/echo  topic={add['topic']}  (Add pca9548)")
    await asyncio.sleep(1.0)

    # 3) probe each requested channel — the firmware latches the channel per Probe.
    for ch in channels:
        ctx.log_line(f"inject_i2c_probe: selecting + scanning mux channel {ch}")
        rec = await injector.probe(
            uid,
            pin_scl=pin_scl,
            pin_sda=pin_sda,
            mux_address=mux_address,
            mux_channel=ch,
            observe_s=observe_s,
        )
        _record(f"ch{ch}", rec)

    ctx.i2c_probe_results = results  # type: ignore[attr-defined]
    if missing_replies:
        raise StageError(f"I2C probe received no reply for: {', '.join(missing_replies)}")


async def _stage_inject_i2c_scan_v1(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Drive a v1 I2C bus scan at the checked-in DUT, per TwoWire port.

    Uses the known-good v1 firmware's ``I2CBusScanRequest`` (which carries an
    explicit ``i2c_port_number`` + pins) to prove which port reaches the STEMMA
    sensors — settles 'devices unreachable' vs 'WS bus-instance bug'. Scans each
    port in ``ports`` (default ``[0, 1]``) on ``pin_scl``/``pin_sda`` and logs a
    machine-greppable ``I2C_SCAN_VERDICT port=<n> found=[0x..]`` per port.
    Requires protomq up + secrets pointing at it (v1 device)."""
    if not ctx.protomq_host or not ctx.protomq_port:
        raise StageError("inject_i2c_scan_v1 needs protomq running (launch_protomq before this)")
    ports = [int(p) for p in stage.get("ports", [0, 1])]
    pin_scl = int(stage.get("pin_scl", 40))
    pin_sda = int(stage.get("pin_sda", 41))
    freq = int(stage.get("freq", 100000))
    checkin_timeout = float(stage.get("checkin_timeout_s", 150.0))
    observe_s = float(stage.get("observe_s", 15.0))
    io_user = _job_io_user(ctx)
    api_url = stage.get("protomq_api_url") or getattr(ctx, "protomq_api_url", "") or None
    injector = WsSignalInjector(
        broker_host=ctx.protomq_host,
        mqtt_port=ctx.protomq_port,
        api_url=api_url,
        io_username=io_user,
        **_checkin_watch_kwargs(ctx, stage, "inject_i2c_scan_v1"),
    )
    ctx.log_line(f"inject_i2c_scan_v1: waiting ≤{checkin_timeout:.0f}s for DUT checkin")
    try:
        uid = await injector.wait_for_checkin(timeout=checkin_timeout)
    except WsInjectError as exc:
        raise StageError(f"inject_i2c_scan_v1: cannot observe checkin ({exc})") from exc
    if not uid:
        raise StageError(f"inject_i2c_scan_v1: no DUT checkin within {checkin_timeout:.0f}s")
    ctx.log_line(f"inject_i2c_scan_v1: device checked in (uid={uid})")
    results: dict[int, list[int]] = {}
    for port in ports:
        ctx.log_line(f"inject_i2c_scan_v1: scanning port {port} (SCL={pin_scl} SDA={pin_sda})")
        rec = await injector.i2c_scan(
            uid, port=port, scl=pin_scl, sda=pin_sda, freq=freq, observe_s=observe_s
        )
        found = rec["found"]
        results[port] = found
        hexs = " ".join(f"0x{a:02x}" for a in found) or "(none)"
        ctx.log_line(f"I2C_SCAN_VERDICT port={port} found=[{hexs}] uid={uid}")
        ctx.transcript.append(
            {
                "at": _now_iso(),
                "cmd": f"protomq echo → v1 I2C scan (port {port})",
                "exit": 0,
                "stdout": f"found=[{hexs}]\nreq(hex)={rec['payload_hex']}\n"
                f"resp(hex)={rec['response_hex']}",
                "stderr": "",
            }
        )
    ctx.i2c_scan_v1_results = results  # type: ignore[attr-defined]


async def _stage_inject_i2c_settings(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Add v2 I2C sensor components WITH custom settings and capture readings + errors.

    Proves the driver custom-settings path end-to-end over protomq: for each test, (re)``Add``
    the component (``Add`` replaces, so changing a setting is just another Add) with the given
    ``settings`` map, then observe the device's i2c ``Event`` readings AND any
    ``DeviceToBroker.error`` (a rejected/unsupported/out-of-range setting). Logs a
    machine-greppable ``I2C_SETTINGS_VERDICT label=<> status=ok|error|no_event readings={..}
    errors=[..]`` per test.

    Stage params:
      ``tests``: list of dicts, each ``{label, name (component dir, e.g. "bmp581"),
        address (int), mux_channel (int|null — null = direct bus), types (list of
        ws.sensor.Type ints, e.g. [6,27] = PRESSURE,ALTITUDE), period (float s, optional),
        settings (dict key->int|float|bool|str, optional), expect ("ok"|"error", optional doc)}``.
      ``mux_address`` (default 0x77), ``pin_scl``/``pin_sda`` (40/41), ``period`` (default 1.0),
      ``checkin_timeout_s``, ``observe_s`` (default 12). Requires protomq up + secrets
      pointing at it.
    """
    if not ctx.protomq_host or not ctx.protomq_port:
        raise StageError(
            "inject_i2c_settings needs protomq running (launch_protomq before this stage)"
        )
    tests = stage.get("tests") or []
    if not tests:
        raise StageError("inject_i2c_settings: no 'tests' provided")
    mux_address = int(stage.get("mux_address", 0x77))
    pin_scl = int(stage.get("pin_scl", 40))
    pin_sda = int(stage.get("pin_sda", 41))
    default_period = float(stage.get("period", 1.0))
    checkin_timeout = float(stage.get("checkin_timeout_s", 150.0))
    observe_s = float(stage.get("observe_s", 12.0))
    io_user = _job_io_user(ctx)
    api_url = stage.get("protomq_api_url") or getattr(ctx, "protomq_api_url", "") or None
    injector = WsI2cProbeInjector(
        broker_host=ctx.protomq_host,
        mqtt_port=ctx.protomq_port,
        api_url=api_url,
        io_username=io_user,
        **_checkin_watch_kwargs(ctx, stage, "inject_i2c_settings"),
    )
    ctx.log_line(
        f"inject_i2c_settings: waiting ≤{checkin_timeout:.0f}s "
        f"for DUT checkin on {io_user}/ws-d2b/#"
    )
    try:
        uid = await injector.wait_for_checkin(timeout=checkin_timeout)
    except WsI2cInjectError as exc:
        raise StageError(f"inject_i2c_settings: cannot observe checkin ({exc})") from exc
    if not uid:
        raise StageError(f"inject_i2c_settings: no DUT checkin within {checkin_timeout:.0f}s")
    ctx.log_line(f"inject_i2c_settings: device checked in (uid={uid})")

    # Register the mux once if any test sits behind it (driver needs the mux on the bus).
    if any(t.get("mux_channel") is not None for t in tests):
        ctx.log_line(f"inject_i2c_settings: registering pca9548 @ 0x{mux_address:02x}")
        await injector.add_mux(uid, mux_address=mux_address, pin_scl=pin_scl, pin_sda=pin_sda)
        await asyncio.sleep(1.0)

    results: list[dict[str, Any]] = []
    for t in tests:
        label = str(t.get("label") or t.get("name") or "test")
        mux_ch = t.get("mux_channel")
        rec = await injector.add_and_observe(
            uid,
            pin_scl=pin_scl,
            pin_sda=pin_sda,
            address=int(t["address"]),
            name=str(t["name"]),
            types=[int(x) for x in t.get("types", [])],
            period=float(t.get("period", default_period)),
            mux_address=(mux_address if mux_ch is not None else 0),
            mux_channel=int(mux_ch) if mux_ch is not None else 0,
            settings=t.get("settings"),
            observe_s=observe_s,
        )
        readings = rec["readings"]
        errors = rec["errors"]
        got = rec["got_event"]
        rd = ", ".join(f"{k}={v}" for k, v in sorted(readings.items())) or "(none)"
        er = " | ".join(e for e in errors if e) or "(none)"
        status = "error" if errors else ("ok" if got else "no_event")
        ctx.log_line(
            f"I2C_SETTINGS_VERDICT label={label} status={status} "
            f"readings={{{rd}}} errors=[{er}] uid={uid}"
        )
        ctx.transcript.append(
            {
                "at": _now_iso(),
                "cmd": f"protomq echo → i2c Add+settings ({label})",
                "exit": 0 if (got and not errors) else 1,
                "stdout": (
                    f"status={status} readings={{{rd}}} errors=[{er}]\n"
                    f"settings={t.get('settings')}\npayload(hex)={rec['payload_hex']}"
                ),
                "stderr": er if errors else ("" if got else "no event received"),
            }
        )
        results.append({"label": label, "status": status, "readings": readings, "errors": errors})
        await asyncio.sleep(0.5)
    ctx.i2c_settings_results = results  # type: ignore[attr-defined]


async def _stage_verify_checkin(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Verify the freshly-flashed+configured DUT checks in to the broker.

    The lightweight smoke test: after flash → secrets → power-cycle, watch MQTT
    for the device's pinConfigComplete on ``<user>/wprsnpr/#`` and log a
    machine-greppable ``CHECKIN_VERDICT ok=true|false``. No signal is injected —
    this just proves the end-to-end path (flash, secrets, WiFi, broker) works,
    which is the right default gate while the pixelWrite regression is parked.
    Requires protomq up (``launch_protomq``) and the DUT booted with secrets.
    """
    # ``via: serial`` — verify the checkin from the SERIAL log instead of the local
    # protomq broker. Needed when the DUT registers with a broker the controller
    # can't observe (e.g. an AirLift board on an isolated WiFi checking in to the
    # io.adafruit.com CLOUD, since the strict local protomq rejects the AirLift's
    # MQTT CONNECT). Watches the captured serial.log for the WS registration banner.
    if stage.get("via") == "serial":
        marker = re.compile(
            stage.get("marker", r"Registration and configuration complete"), re.IGNORECASE
        )
        timeout = float(stage.get("checkin_timeout_s", 180.0))
        ctx.log_line(
            f"verify_checkin (serial): waiting ≤{timeout:.0f}s for {marker.pattern!r} on serial"
        )
        ok = await _await_serial_marker(ctx.serial_log_path, marker, timeout)
        ctx.log_line(f"CHECKIN_VERDICT ok={'true' if ok else 'false'}")
        ctx.checkin_ok = ok  # type: ignore[attr-defined]
        if ok and stage.get("no_reset_after") is not False:
            ctx.checkin_serial_offset = _serial_size(ctx.serial_log_path)
        if not ok and not stage.get("soft", False):
            raise StageError(
                f"verify_checkin (serial): {marker.pattern!r} not seen within {timeout:.0f}s "
                "(device booted with secrets pointing at the right broker?)"
            )
        return

    if not ctx.protomq_host or not ctx.protomq_port:
        raise StageError("verify_checkin needs protomq running (launch_protomq before this stage)")
    io_user = _job_io_user(ctx, stage)
    checkin_timeout = float(stage.get("checkin_timeout_s", 120.0))
    await _ensure_boot_identity(stage, ctx)
    rejected: dict[str, str] = {}
    watch = _checkin_watch_kwargs(ctx, stage, "verify_checkin", rejected)
    expect: CheckinExpectation = watch["expect"]
    # Watch for a check-in on EITHER the v1 topic (<user>/wprsnpr/# pinConfig
    # Complete) or the v2 topic (<user>/ws-d2b/<uid> ws.checkin) and take the
    # first that lands. WipperSnapper v2 publishes its checkin on ws-d2b, which
    # the v1-only watcher never saw (=> false ok=false). proto: v1|v2|auto.
    # Only the job's own user is watched, and only a uid matching the DUT's
    # board id / MAC counts: other boards on the bench whose secrets point at
    # this broker host join every job's (anonymous) broker, and accepting one
    # of them was a false pass that sent the injects to the wrong device.
    from hil_controller.adapters.ws_i2c_inject import WsI2cProbeInjector
    proto = str(stage.get("proto", "auto")).lower()
    watchers: dict[Any, str] = {}
    if proto in ("v1", "auto"):
        w1 = WsSignalInjector(
            broker_host=ctx.protomq_host, mqtt_port=ctx.protomq_port, io_username=io_user,
            **watch,
        )
        watchers[asyncio.create_task(w1.wait_for_checkin(timeout=checkin_timeout))] = "v1"
    if proto in ("v2", "auto"):
        w2 = WsI2cProbeInjector(
            broker_host=ctx.protomq_host, mqtt_port=ctx.protomq_port, io_username=io_user,
            **watch,
        )
        watchers[asyncio.create_task(w2.wait_for_checkin(timeout=checkin_timeout))] = "v2"
    fresh = (
        "; fresh check-in only, the DUT was reset after the broker started"
        if watch["fresh_only"] else ""
    )
    ctx.log_line(
        f"verify_checkin: waiting <={checkin_timeout:.0f}s for DUT checkin "
        f"(proto={proto}; v1 {io_user}/wprsnpr/#, v2 {io_user}/ws-d2b/#; "
        f"expect {expect.describe()}{fresh})"
    )
    if not expect.known:
        ctx.log_line(
            "verify_checkin: WARNING board id / MAC of the DUT unknown (no "
            "wipper_boot_out.txt read, no expect_board_id); accepting any device "
            f"under {io_user}, so give each job a unique IO username"
        )
    uid = None
    matched = None
    recorded = _recorded_checkin(ctx, io_user, expect, proto, watch["fresh_only"], rejected)
    if recorded is not None:
        uid, matched = recorded
        for t in watchers:
            t.cancel()
        watchers = {}
    pending = set(watchers)
    while pending and not uid:
        done, pending = await asyncio.wait(
            pending, timeout=checkin_timeout + 5.0, return_when=asyncio.FIRST_COMPLETED
        )
        if not done:
            break  # overall timeout
        for t in done:
            r = None if t.cancelled() or t.exception() else t.result()
            if r:
                uid, matched = r, watchers[t]
                break
    for t in pending:
        t.cancel()
    ok = bool(uid)
    ignored = f" ignored={','.join(sorted(rejected))}" if rejected else ""
    ctx.log_line(
        f"CHECKIN_VERDICT ok={'true' if ok else 'false'} uid={uid or ''} "
        f"proto={matched or proto}{ignored}"
    )
    ctx.checkin_ok = ok  # type: ignore[attr-defined]
    if ok:
        ctx.protomq_io_user = io_user  # the topic user the DUT really uses
        # Arm the no-reset-after-check-in guard from here (run_stages checks it).
        if ctx.serial_log_path and stage.get("no_reset_after") is not False:
            ctx.checkin_serial_offset = _serial_size(ctx.serial_log_path)
    if ok and matched == "v2":
        # Reuse this check-in's uid: a later inject_protobuf publishes to
        # <user>/ws-b2d/<uid> straight away instead of waiting for a *new*
        # check-in that never comes (issue #27).
        ctx.protomq_uid = uid or ""
    elif ok and matched == "v1":
        # Same for a v1 device: inject_protobuf sends v1 messages to
        # <user>/wprsnpr/<uid>/signals/broker/<sub>.
        ctx.protomq_uid_v1 = uid or ""
    # ``soft``: log the verdict but DON'T fail the job on a no-checkin. This lets a
    # caller (e.g. the version-bisection runner) distinguish a *broken firmware*
    # that flashed+booted but never connected (job finishes, CHECKIN_VERDICT
    # ok=false) from an *infrastructure* failure that errored before this stage
    # (no verdict line at all → flash/boot/host problem → recover + retry, not a
    # firmware verdict). The default stays strict (raise) for smoke-test gating.
    if not ok and not stage.get("soft", False):
        others = (
            f"; ignored other device(s) {', '.join(sorted(rejected))}" if rejected else ""
        )
        raise StageError(
            f"verify_checkin: no DUT checkin ({expect.describe()}) on "
            f"{io_user}/wprsnpr/# or {io_user}/ws-d2b/# within {checkin_timeout:.0f}s"
            f"{others} (device booted with secrets pointing at protomq?)"
        )


def _recorded_checkin(
    ctx: BenchContext,
    io_user: str,
    expect: CheckinExpectation,
    proto: str,
    fresh_only: bool,
    rejected: dict[str, str],
) -> tuple[str, str] | None:
    """A check-in the job's recorder saw before this watcher subscribed.

    After a reset (``fresh_only``) only one received since the DUT's last
    reset counts (the recorder keeps receive times, unlike protoMQ's
    ``state/clients``); without one, any since the broker started. Must match
    the DUT's expectation like a live one. Returns ``(uid, proto)`` or None.
    """
    recorder = ctx.checkin_recorder
    if recorder is None:
        return None
    from hil_controller.adapters.checkin_recorder import recorder_note

    since = ctx.last_reset_at if fresh_only else 0.0
    for rec in reversed(recorder.checkins_since(since, io_user)):
        if proto in ("v1", "v2") and rec.proto != proto:
            continue
        why = expect.mismatch(rec.uid)
        if why is not None:
            rejected.setdefault(rec.uid, f"recorded check-in: {why}")
            continue
        ctx.log_line(
            f"verify_checkin: {recorder_note(rec, since)} (recorded on the job broker "
            "before this watcher subscribed)"
        )
        return rec.uid, rec.proto
    return None


async def _ensure_boot_identity(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Best-effort: read the DUT's board id / MAC from its boot_out if not known yet.

    One read-only look at the DUT's own MSC drive (``msc_filter``). Any failure
    is logged and ignored; the check-in then falls back to the username filter.
    Skipped when the stage pins ``expect_uid`` / ``expect_board_id`` or turns
    ``match_identity`` off.
    """
    if ctx.dut_board_id or stage.get("match_identity") is False:
        return
    if stage.get("expect_uid") or stage.get("expect_board_id") or stage.get("via") == "serial":
        return
    msc_filter = stage.get("msc_filter") or ctx.msc_filter
    if not msc_filter or stage.get("read_boot_out") is False:
        return
    try:
        files = await read_msc_files(
            ctx.dut_transport, msc_filter=msc_filter, globs=("wipper_boot_out.txt",)
        )
    except Exception as exc:  # noqa: BLE001 — identity is optional, never fatal
        ctx.log_line(f"verify_checkin: could not read wipper_boot_out.txt ({exc})")
        return
    for path, content in (files or {}).items():
        if path.rsplit("/", 1)[-1] == "wipper_boot_out.txt" and isinstance(content, str):
            _remember_boot_identity(ctx, content)


#: Registry of stage type → handler. Extend (don't edit the orchestrator) to
#: add new mechanisms — e.g. ``tinyuf2_install``, ``picotool``.

async def _stage_inject_protobuf(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Send one protobuf message to the checked-in DUT through the job's protoMQ.

    The generic sender (docs/api.md "Sending protobufs"). Publishes with protoMQ
    ``POST /api/echo``. Exactly one payload source:

      message_type + payload_json
                    any broker->device message by fully-qualified name, e.g.
                    ``ws.display.B2D``, ``ws.i2c.Add``, ``ws.signal.BrokerToDevice``
                    (v2) or ``wippersnapper.signal.v1.DisplayRequest``,
                    ``wippersnapper.display.v1.DisplayWrite`` (v1). The job's
                    protoMQ validates every field against the protos it imported
                    (errors name the field path; snake_case keys are accepted) and
                    wraps it: v2 in ``ws.signal.BrokerToDevice`` on
                    ``<user>/ws-b2d/<uid>``, v1 in its ``signals/broker/<sub>``
                    request on ``<user>/wprsnpr/<uid>/signals/broker/<sub>``.
      payload_json  alone: a ``ws.signal.BrokerToDevice`` object (as before).
      payload_hex   raw ``ws.signal.BrokerToDevice`` bytes (hex; spaces ok).
      kind          a builder: ``display_add`` / ``display_write`` /
                    ``display_modify`` / ``display_remove`` (SPI TFT / EPD, I2C
                    OLED / char LCD / LED backpack; ``params.proto`` alpha.6
                    (default) / alpha.5 / v1, or ``params.api`` v2 / v1; see
                    adapters/ws_display_json.py), or ``display_add_i8080`` (the
                    hand-encoded i8080 Add, ``params.proto`` alpha.1 / alpha.2 /
                    alpha.5 default).

    Other params:
      protobuf_ref  optional guard: fail unless the job's broker imported this
                    ref (branch name or SHA prefix). One broker per job, so a
                    stage cannot switch protos; pin ``params.protobuf_ref``.
      echo          true, or ``{timeout_s: 5, settle_s: 0.5, expect_reply: false,
                    fail_on_error: true}``: capture the broker's delivery of the
                    message and the device's replies, decode them with the job's
                    protoMQ, log ``PROTO_ECHO`` lines + ``PROTO_SEND_VERDICT``,
                    and append a record to the ``proto-echo.jsonl`` asset.
      uid / topic   target override; otherwise the check-in uid (v2, or v1 for
                    v1 messages) from verify_checkin, or wait for a check-in.
      checkin_timeout_s (150), settle_s (post-send hold, 0).
      io_username   topic user override; default: the user verify_checkin saw
                    the DUT check in under, else the IO_USERNAME written to the
                    DUT's secrets for this job (see :func:`_job_io_user`).
      expect_i2c    optional reading bounds / sea-level reference assertion.
      observe_s     event observation window for expect_i2c (default 12).

    Emits ``INJECT_VERDICT published=true topic=<t> bytes=<n> kind=<k>``.
    """
    if not ctx.protomq_host or not ctx.protomq_port:
        raise StageError(
            "inject_protobuf needs protomq running (launch_protomq before this stage)"
        )
    from hil_controller.adapters import proto_send
    from hil_controller.adapters.ws_i2c_inject import WsI2cProbeInjector

    io_user = _job_io_user(ctx, stage)
    checkin_timeout = float(stage.get("checkin_timeout_s", 150.0))
    settle = float(stage.get("settle_s", 0.0))
    api_url = stage.get("protomq_api_url") or getattr(ctx, "protomq_api_url", "") or None
    inj = WsI2cProbeInjector(
        broker_host=ctx.protomq_host,
        mqtt_port=ctx.protomq_port,
        api_url=api_url,
        io_username=io_user,
        **_checkin_watch_kwargs(ctx, stage, "inject_protobuf"),
    )

    payload_hex = stage.get("payload_hex")
    payload_json = stage.get("payload_json")
    message_type = stage.get("message_type")
    kind = stage.get("kind")
    if sum(x is not None for x in (payload_hex, payload_json, kind)) != 1:
        raise StageError("inject_protobuf needs exactly one of payload_json, payload_hex, kind")
    if message_type is not None and payload_json is None:
        raise StageError("inject_protobuf: message_type goes with payload_json")

    await _check_protobuf_ref(stage, ctx)

    api = "v2"
    v1_suffix = ""
    sent_json: Any = None
    if kind in _DISPLAY_JSON_KINDS:
        from hil_controller.adapters.ws_display_json import (
            LAYOUT_VERSION,
            DisplayParamError,
            build_display_message,
        )

        p = dict(stage.get("params") or {})
        try:
            message_type, payload_json, layout = build_display_message(
                kind.removeprefix("display_"),
                p,
                proto=p.get("proto") or stage.get("proto"),
                api=p.get("api") or stage.get("api"),
            )
        except DisplayParamError as exc:
            raise StageError(f"inject_protobuf {kind}: {exc}") from exc
        ctx.log_line(f"inject_protobuf: {kind} proto={layout} type={message_type}")
        if layout in LAYOUT_VERSION and ctx.protobuf_source is not None:
            src = await ctx.protobuf_source()
            want = LAYOUT_VERSION[layout]
            have = src.get("version", "")
            if have and have != want and not stage.get("allow_layout_mismatch"):
                raise StageError(
                    f"inject_protobuf {kind}: display proto {layout} expects Wippersnapper_"
                    f"Protobuf {want}, but this job's protoMQ imported {have} "
                    f"(protobuf_ref {src.get('ref') or '?'} @ {src.get('sha', '')[:10]}). "
                    "Pin params.protobuf_ref to the firmware's layout (docs/api.md "
                    "'protoMQ and protobuf refs') or set params.proto to match"
                )
    if message_type is not None:
        if ctx.encode_message is None:
            raise StageError("message_type requires the job's ProtoMQ encoder")
        try:
            encoded = await ctx.encode_message(str(message_type), payload_json)
        except Exception as exc:  # noqa: BLE001 - the node validator names the field
            raise StageError(f"inject_protobuf {message_type}: {exc}") from exc
        payload = bytes.fromhex(encoded["hex"])
        api = encoded.get("api", "v2")
        v1_suffix = encoded.get("v1_topic_suffix") or ""
        sent_json = encoded.get("normalized")
        path = ".".join(encoded.get("path") or []) or "(envelope)"
        ctx.log_line(
            f"PROTO_SEND type={encoded.get('type', message_type)} api={api} "
            f"envelope={encoded.get('envelope', '')} path={path}"
        )
        ctx.log_line(f"PROTOBUF_JSON normalized={json.dumps(sent_json, separators=(',', ':'))}")
    elif payload_json is not None:
        if ctx.encode_protobuf is None:
            raise StageError("payload_json requires a per-job ProtoMQ schema encoder")
        encoded = await ctx.encode_protobuf(payload_json)
        payload = bytes.fromhex(encoded["hex"])
        sent_json = encoded.get("normalized")
        ctx.log_line(f"PROTOBUF_JSON normalized={encoded['normalized']}")
    elif payload_hex:
        payload = bytes.fromhex(payload_hex.replace(" ", ""))
    elif kind == "display_add_i8080":
        from hil_controller.adapters.ws_display_inject import (
            build_display_add_i8080,
            resolve_i8080_layout,
        )

        p = stage.get("params", {})
        # Wire layout of the flashed firmware's display.proto (alpha.1 / alpha.2 /
        # alpha.5 = Protobuf#246, the default; #247 has no i8080 arm and is
        # refused). params.proto wins over a stage-level proto.
        try:
            layout = resolve_i8080_layout(p.get("proto") or stage.get("proto"))
        except ValueError as exc:
            raise StageError(f"inject_protobuf display_add_i8080: {exc}") from exc
        ctx.log_line(f"inject_protobuf: display_add_i8080 proto={layout}")
        try:
            payload = build_display_add_i8080(
                name=p.get("name", "tft-i8080"),
                driver=p.get("driver", "ST7789"),
                data_pins=p["data_pins"],
                cs=p["cs"],
                dc=p["dc"],
                rst=p["rst"],
                width=int(p.get("width", 320)),
                height=int(p.get("height", 170)),
                rotation=int(p.get("rotation", 1)),
                text_size=int(p.get("text_size", 2)),
                status_bar=bool(p.get("status_bar", True)),
                wr=p.get("wr"),
                rd=p.get("rd"),
                # backlight / power are sent only for alpha.1 / alpha.2; later
                # layouts make them board defines in the firmware.
                backlight=p.get("backlight"),
                power=p.get("power"),
                backlight_inverted=bool(p.get("backlight_inverted", False)),
                power_inverted=bool(p.get("power_inverted", False)),
                proto=layout,
            )
        except ValueError as exc:
            raise StageError(f"inject_protobuf display_add_i8080: {exc}") from exc
    else:
        raise StageError(
            f"inject_protobuf: unknown kind {kind!r} (display_add / display_write / "
            "display_modify / display_remove / display_add_i8080), or use payload_json"
        )

    topic = stage.get("topic")
    uid = stage.get("uid")
    if api == "v1":
        if not topic:
            uid = uid or ctx.protomq_uid_v1
            if not uid:
                ctx.log_line(
                    f"inject_protobuf: waiting <={checkin_timeout:.0f}s for a v1 checkin on "
                    f"{io_user}/wprsnpr/#"
                )
                v1 = WsSignalInjector(
                    broker_host=ctx.protomq_host, mqtt_port=ctx.protomq_port,
                    io_username=io_user,
                    **_checkin_watch_kwargs(ctx, stage, "inject_protobuf"),
                )
                uid = await v1.wait_for_checkin(timeout=checkin_timeout)
                if not uid:
                    raise StageError("inject_protobuf: no v1 DUT checkin observed")
            ctx.protomq_uid_v1 = uid
            topic = proto_send.v1_topic(io_user, uid, v1_suffix)
    elif not topic:
        uid = uid or ctx.protomq_uid
        if not uid:
            ctx.log_line(
                f"inject_protobuf: waiting <={checkin_timeout:.0f}s for checkin on "
                f"{io_user}/ws-d2b/#"
            )
            uid = await inj.wait_for_checkin(timeout=checkin_timeout)
            if not uid:
                raise StageError("inject_protobuf: no DUT checkin observed")
        ctx.protomq_uid = uid
        topic = inj.b2d_topic(uid)

    echo = stage.get("echo")
    label = kind or message_type or "raw"
    if stage.get("expect_i2c"):
        if echo:
            raise StageError("inject_protobuf: use either echo or expect_i2c, not both")
        from hil_controller.adapters.protobuf_probe import publish_and_check_i2c

        proof = await publish_and_check_i2c(
            inj, topic, payload, stage["expect_i2c"],
            observe_s=float(stage.get("observe_s", 12)),
        )
        ctx.log_line(f"I2C_COMPONENT_VERDICT label={stage.get('label', kind or 'json')} {proof}")
        resp: Any = {"status": "OK", "observed": True}
    elif echo:
        resp = await _send_with_echo(
            stage, ctx, inj, topic=topic, payload=payload, api=api, uid=uid or "",
            io_user=io_user, label=str(label), sent_json=sent_json,
        )
    else:
        resp = await inj._echo(topic, payload)
    ctx.log_line(
        f"INJECT_VERDICT published=true topic={topic} bytes={len(payload)} "
        f"kind={kind or 'raw'} resp={resp}"
    )
    ctx.log_line(f"inject payload hex: {payload.hex(' ')}")
    if settle > 0:
        ctx.log_line(
            f"holding {settle:.0f}s post-inject (panel paint / camera capture window)"
        )
        await asyncio.sleep(settle)


def _echo_default_timeout(stage: dict[str, Any]) -> float:
    """Default echo window: 5 s, or 20 s for an EPD display Add / Modify (an
    e-paper init and first refresh can take well over 5 s before the firmware
    reports a failure). Override with ``echo.timeout_s`` (e.g. for an EPD
    Write, whose params carry no ``display_class``)."""
    params = stage.get("params") if isinstance(stage.get("params"), dict) else {}
    if (
        stage.get("kind") in _DISPLAY_JSON_KINDS
        and str((params or {}).get("display_class", "")).lower() == "epd"
    ):
        return 20.0
    return 5.0


#: ``inject_protobuf`` kinds built as JSON for the job's protoMQ encoder.
_DISPLAY_JSON_KINDS = frozenset(
    {"display_add", "display_write", "display_modify", "display_remove"}
)


async def _check_protobuf_ref(stage: dict[str, Any], ctx: BenchContext) -> None:
    """A stage-level ``protobuf_ref`` must match what the job's broker imported."""
    want = stage.get("protobuf_ref")
    if not want:
        return
    if ctx.protobuf_source is None:
        raise StageError(
            f"inject_protobuf: protobuf_ref {want!r} given but this job cannot report "
            "which protos its protoMQ imported"
        )
    src = await ctx.protobuf_source()
    want = str(want).strip()
    sha = src.get("sha", "")
    hex_ref = len(want) >= 7 and all(c in "0123456789abcdefABCDEF" for c in want)
    if want == src.get("ref") or (hex_ref and sha.lower().startswith(want.lower())):
        return
    raise StageError(
        f"inject_protobuf: stage protobuf_ref {want!r} differs from the job's broker "
        f"protobuf_ref {src.get('ref')!r} (sha {sha[:10] or '?'}, VERSION "
        f"{src.get('version') or '?'}). One protoMQ per job: set params.protobuf_ref "
        "on the job instead"
    )


async def _send_with_echo(
    stage: dict[str, Any],
    ctx: BenchContext,
    inj: Any,
    *,
    topic: str,
    payload: bytes,
    api: str,
    uid: str,
    io_user: str,
    label: str,
    sent_json: Any,
) -> Any:
    """Publish with an echo capture; log + record what the broker and DUT saw."""
    from hil_controller.adapters import proto_send

    opts = stage.get("echo")
    opts = dict(opts) if isinstance(opts, dict) else {}
    timeout_s = float(
        opts.get("timeout_s", stage.get("echo_timeout_s", _echo_default_timeout(stage)))
    )
    settle_s = float(opts.get("settle_s", 0.5))
    expect_reply = bool(opts.get("expect_reply", stage.get("expect_reply", False)))
    fail_on_error = bool(opts.get("fail_on_error", True))
    if uid:
        topics = proto_send.watch_topics(api, io_user, uid)
    else:  # explicit topic, no uid: watch it and its d2b twin
        topics = [topic] + ([topic.replace("/ws-b2d/", "/ws-d2b/")] if "/ws-b2d/" in topic else [])
    stats: dict[str, Any] = {}
    try:
        resp, frames = await proto_send.publish_with_capture(
            broker_host=ctx.protomq_host,
            mqtt_port=ctx.protomq_port,
            topics=topics,
            publish=lambda: inj._echo(topic, payload),
            timeout_s=timeout_s,
            settle_s=settle_s,
            stats=stats,
        )
    except proto_send.EchoError as exc:
        raise StageError(f"inject_protobuf echo: {exc}") from exc
    if stats.get("ignored_before_send"):
        ctx.log_line(
            f"PROTO_ECHO ignored {stats['ignored_before_send']} frame(s) that arrived "
            "before the send (not replies to it)"
        )
    decoded: list[dict[str, Any]]
    if frames and ctx.decode_protobuf is not None:
        try:
            decoded = await ctx.decode_protobuf(frames)
        except Exception as exc:  # noqa: BLE001 - keep the raw frames
            ctx.log_line(f"PROTO_ECHO decode failed: {exc}")
            decoded = [dict(f, decoded=False) for f in frames]
    else:
        decoded = [dict(f, decoded=False) for f in frames]
    # Re-attach raw hex/timing (the decoder returns topic + json only).
    merged = [{**raw, **dec} for raw, dec in zip(frames, decoded, strict=False)]
    summary = proto_send.summarize_echo(sent_topic=topic, sent_hex=payload.hex(), decoded=merged)
    for frame in merged:
        direction = "d2b" if proto_send.is_reply(frame.get("topic", "")) else "b2d"
        body = (
            json.dumps(frame.get("json"), separators=(",", ":"))
            if frame.get("decoded") else f"hex={frame.get('hex', '')}"
        )
        ctx.log_line(
            f"PROTO_ECHO dir={direction} t={frame.get('t_s', '?')}s topic={frame.get('topic')} "
            f"type={frame.get('name', '?')} {body}"
        )
    ctx.log_line(
        f"PROTO_SEND_VERDICT label={label} published=true echoed="
        f"{'true' if summary['echoed'] else 'false'} replies={len(summary['replies'])} "
        f"errors={len(summary['errors'])} api={api} topic={topic}"
    )
    record = {
        "at": _now_iso(),
        "label": label,
        "api": api,
        "topic": topic,
        "watched": topics,
        "sent_hex": payload.hex(),
        "sent_json": sent_json,
        "timeout_s": timeout_s,
        "ignored_before_send": stats.get("ignored_before_send", 0),
        **summary,
    }
    if ctx.proto_echo_path:
        try:
            # Same masking as every log line (credentials never normally
            # appear in these protobufs, but a payload can carry anything).
            line = mask_values(json.dumps(record), ctx._secret_values())
            with open(ctx.proto_echo_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            ctx.log_line(f"PROTO_ECHO could not write {ctx.proto_echo_path}: {exc}")
    soft = bool(stage.get("soft", False))
    problems = []
    if not summary["echoed"]:
        problems.append(
            f"the broker never delivered the sent message on {topic} within {timeout_s:.0f}s"
        )
    if expect_reply and not summary["replies"]:
        problems.append(f"no device reply within {timeout_s:.0f}s (expect_reply)")
    if fail_on_error and summary["errors"]:
        problems.append(
            "device replied with ws.error: "
            + "; ".join(json.dumps(e.get("json"))[:300] for e in summary["errors"])
        )
    if problems and not soft:
        raise StageError("inject_protobuf echo: " + " | ".join(problems))
    return resp


def _camera_exposure_log_line(headers: Any, exposure_us: int, gain: float) -> str:
    """Log line for what the camera-server applied to a manual full-res still.

    The camera-server (tools/camera-server, PR #58) reports ``X-Exposure-Us``,
    ``X-Analogue-Gain`` and ``X-Manual-Exposure-Verified`` on a manual
    ``?full=1&exposure=..`` still, and returns 503 instead of an auto-exposed
    frame. A host still running the older server sends none of them and may
    hand back an auto-exposed frame silently, so flag that as a WARNING; a
    current server on a backend without manual stills (v4l2) falls back to the
    warm frame with no headers too. Any verified value other than ``true`` is
    also a WARNING.
    """
    applied = headers.get("X-Exposure-Us")
    applied_gain = headers.get("X-Analogue-Gain")
    verified = headers.get("X-Manual-Exposure-Verified")
    if applied is None or verified is None:
        return (
            f"capture_display: WARNING camera did not report the applied exposure "
            f"(requested exposure_us={exposure_us} gain={gain}; missing "
            f"X-Exposure-Us/X-Manual-Exposure-Verified) and may have returned an "
            f"auto-exposed frame. Either the camera-server on this host predates "
            f"manual-exposure verification (redeploy it: scripts/deploy-camera-server.sh), "
            f"or its camera backend cannot take manual full-res stills (e.g. v4l2) and "
            f"served the warm frame instead."
        )
    if str(verified).strip().lower() != "true":
        return (
            f"capture_display: WARNING camera reported X-Manual-Exposure-Verified={verified}: "
            f"the requested manual exposure was not confirmed applied "
            f"(applied exposure_us={applied} gain={applied_gain}; requested "
            f"exposure_us={exposure_us} gain={gain}); the frame may be auto-exposed."
        )
    return (
        f"capture_display: camera applied exposure_us={applied} gain={applied_gain} "
        f"verified={verified} (requested exposure_us={exposure_us} gain={gain})"
    )


async def _stage_capture_display(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Capture a camera proof of the DUT panel and write it for harvesting.

    Autofocuses then *locks the converged position* (continuous AF drifts during
    the still grab and blurs the text), grabs a sensor-native frame at a *manual
    exposure* bright enough to read a self-lit TFT in a dark bench, optionally
    crops to the device ROI, white-balances the crop (white-patch off the lit
    text, which neutralises the imx708 green cast), and writes a JPEG to ``out``
    (default ``/tmp/hil-display-capture.jpg``). Pair with
    ``params.collect_artifacts`` to surface it as a job asset (the CI proof).

    Params: camera_url, exposure_us (32000 — a dark bench needs a long exposure),
    gain (3.0), autofocus (true), focus_lock (true — lock the converged dioptre),
    focus_position (override the locked dioptre), white_balance (true),
    roi [x,y,w,h,frame_w,frame_h] (skip to keep full frame), out, settle_s.

    Emits ``DISPLAY_CAPTURE_VERDICT saved=<path> ...``.
    """
    import cv2
    import httpx
    import numpy as np

    cam_url = stage.get("camera_url")
    if not cam_url:
        raise StageError("capture_display needs camera_url")
    exposure = int(stage.get("exposure_us", 32000))
    gain = float(stage.get("gain", 3.0))
    out = stage.get("out", "/tmp/hil-display-capture.jpg")
    base = cam_url.rstrip("/")
    locked_pos = None
    if stage.get("autofocus", True):
        try:
            async with httpx.AsyncClient(timeout=10.0) as c:
                resp = await c.post(f"{base}/lens", json={"mode": "auto"})
            await asyncio.sleep(float(stage.get("af_settle_s", 3.0)))
            ctx.log_line("capture_display: continuous autofocus triggered")
            # Lock the converged dioptre so the lens cannot drift mid-grab.
            if stage.get("focus_lock", True):
                pos = stage.get("focus_position")
                if pos is None:
                    try:
                        pos = (resp.json().get("lens") or {}).get("position")
                    except Exception:  # noqa: BLE001
                        pos = None
                if pos is not None:
                    async with httpx.AsyncClient(timeout=10.0) as c:
                        await c.post(
                            f"{base}/lens", json={"mode": "manual", "position": float(pos)}
                        )
                    locked_pos = float(pos)
                    await asyncio.sleep(1.0)
                    ctx.log_line(f"capture_display: focus locked at {locked_pos:.3f} dioptre")
        except Exception as exc:  # noqa: BLE001
            ctx.log_line(f"capture_display: autofocus/lock failed ({exc}); continuing")
    url = f"{base}/?full=1&exposure={exposure}&gain={gain}"
    async with httpx.AsyncClient(timeout=40.0) as c:
        r = await c.get(url)
        r.raise_for_status()
    ctx.log_line(_camera_exposure_log_line(r.headers, exposure, gain))
    im = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
    if im is None:
        raise StageError("capture_display: could not decode camera frame")
    H, W = im.shape[:2]
    roi = stage.get("roi")
    cropped = False
    if roi and len(roi) >= 6:
        x, y, w, h, fw, fh = roi[:6]
        sx, sy = W / float(fw), H / float(fh)
        x, y, w, h = int(x * sx), int(y * sy), int(w * sx), int(h * sy)
        x, y = max(0, x), max(0, y)
        crop = im[y : y + h, x : x + w]
        if crop.size:
            im = crop
            cropped = True
    # White-patch white balance off the brightest pixels (the lit white text),
    # which should be neutral — corrects the imx708 green/cyan cast.
    if stage.get("white_balance", True) and im.size:
        f = im.astype(np.float32)
        lum = f.mean(axis=2)
        thr = float(np.percentile(lum, 98))
        mask = lum >= thr
        if mask.sum() >= 16:
            ref = [f[:, :, i][mask].mean() for i in range(3)]
            g = max(ref) or 1.0
            for i in range(3):
                if ref[i] > 1.0:
                    f[:, :, i] *= g / ref[i]
            im = np.clip(f, 0, 255).astype(np.uint8)
    if cropped:
        im = cv2.resize(im, (im.shape[1] * 2, im.shape[0] * 2), interpolation=cv2.INTER_CUBIC)
    cv2.imwrite(out, im, [cv2.IMWRITE_JPEG_QUALITY, 90])
    ctx.log_line(
        f"DISPLAY_CAPTURE_VERDICT saved={out} exposure_us={exposure} gain={gain} "
        f"focus={f'{locked_pos:.3f}' if locked_pos is not None else 'auto'} "
        f"wb={'yes' if stage.get('white_balance', True) else 'no'} "
        f"frame={W}x{H} cropped={'yes' if cropped else 'no'}"
    )
    settle = float(stage.get("settle_s", 0.0))
    if settle > 0:
        await asyncio.sleep(settle)


async def _resolve_strand_route(
    ctx: BenchContext, strand_id: str
) -> tuple[str | None, str | None, int | None] | None:
    """Look up (base_url, mux_group, mux_channel) to route ``strand_id`` to ctx.device.

    Joins strands → its analog-mux aux (for the API base_url) → the per-device
    channel. Returns None if this device has no route to that strand.
    """
    if not ctx.db_path:
        return None
    from hil_controller.db.connection import get_db

    device_id = ctx.device.get("id")
    async with get_db(ctx.db_path) as db:
        cur = await db.execute(
            "SELECT s.mux_group AS mux_group, a.interface AS base_url, "
            "       ds.mux_channel AS mux_channel "
            "FROM strands s "
            "JOIN device_strands ds ON ds.strand_id = s.id "
            "LEFT JOIN auxes a ON a.id = s.mux_aux_id "
            "WHERE s.id = ? AND ds.device_id = ?",
            (strand_id, device_id),
        )
        row = await cur.fetchone()
    if row is None:
        return None
    return (row["base_url"], row["mux_group"], row["mux_channel"])


async def _mux_endpoint(
    ctx: BenchContext, interface: str, stage: dict[str, Any]
) -> tuple[str, str | None]:
    """Resolve a mux ``interface`` to ``(base_url, token)``.

    A plain URL is used as-is. ``bridge:<host_id>`` (an analog mux running on an
    esp-usbip-bridge) resolves to that host's HTTP API URL and the bearer token
    named by its ``token_env``. An explicit stage ``token`` always wins.
    """
    from hil_controller.hosts.esp_bridge import resolve_aux_interface

    base_url, token = await resolve_aux_interface(ctx.db_path, interface)
    if not base_url:
        raise StageError(f"I2C strand mux interface {interface!r} did not resolve to a URL")
    return base_url, (stage.get("token") or token or None)


async def _stage_select_i2c_strand(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Route a shared I2C component strand to THIS DUT via the analog strand-mux.

    Resolves the mux API URL + group + channel either from explicit stage params
    (``base_url``/``group``/``channel``) or by looking up ``strand_id`` against
    this device's route (``strands``→aux + ``device_strands``). Performs an
    exclusive break-before-make select and logs a greppable
    ``I2C_STRAND_MUX_VERDICT`` line. (The on-strand TCA9548 muxing of individual
    components is handled separately by the WipperSnapper inject stages.)
    """
    base_url = stage.get("base_url")
    group = stage.get("group")
    channel = stage.get("channel")
    strand_id = stage.get("strand_id")
    if (not base_url or not group or channel is None) and strand_id:
        route = await _resolve_strand_route(ctx, strand_id)
        if route is None:
            raise StageError(
                f"select_i2c_strand: no route for strand {strand_id!r} to device "
                f"{ctx.device.get('id')!r}"
            )
        base_url = base_url or route[0]
        group = group or route[1]
        channel = route[2] if channel is None else channel
    if not base_url or not group or channel is None:
        raise StageError(
            "select_i2c_strand: need a resolvable 'strand_id' or explicit "
            "'base_url'+'group'+'channel'"
        )
    base_url, token = await _mux_endpoint(ctx, base_url, stage)
    adapter = AnalogMuxAdapter(base_url, token=token)
    label = f" {strand_id}" if strand_id else ""
    ctx.log_line(f"select_i2c_strand: routing strand{label} -> {group} ch{channel} via {base_url}")
    try:
        result = await adapter.select(str(group), int(channel))
    except AnalogMuxError as exc:
        ctx.log_line(
            f"I2C_STRAND_MUX_VERDICT status=error group={group} channel={channel} error={exc}"
        )
        raise StageError(f"select_i2c_strand: {exc}") from exc
    active = result.get("active") if isinstance(result, dict) else None
    ctx.log_line(
        f"I2C_STRAND_MUX_VERDICT status=ok strand={strand_id} group={group} "
        f"channel={channel} active={active}"
    )


async def _stage_isolate_i2c_strand(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Open every switch on the strand-mux (disconnect the strand from all DUTs)."""
    base_url = stage.get("base_url")
    strand_id = stage.get("strand_id")
    if not base_url and strand_id:
        route = await _resolve_strand_route(ctx, strand_id)
        if route is not None:
            base_url = route[0]
    if not base_url:
        raise StageError("isolate_i2c_strand: need a resolvable 'strand_id' or explicit 'base_url'")
    base_url, token = await _mux_endpoint(ctx, base_url, stage)
    adapter = AnalogMuxAdapter(base_url, token=token)
    ctx.log_line(f"isolate_i2c_strand: opening all switches via {base_url}")
    try:
        await adapter.isolate()
    except AnalogMuxError as exc:
        raise StageError(f"isolate_i2c_strand: {exc}") from exc
    ctx.log_line("I2C_STRAND_MUX_VERDICT status=isolated")


# --------------------------------------------------------------------------- #
# Real IO stack (staging / dev-lan): REST feeds API + ws-w2b/ws-b2w/ws-r2b    #
# --------------------------------------------------------------------------- #
#
# WipperSnapper v2 on the real Adafruit IO stack (io-rails "WS V2") moves the
# component lifecycle to the Rails API — a feed create/update/destroy emits JSON
# ``{action: addComponent|modifyComponent|removeComponent, ...}`` on
# ``{user}/ws-r2b/{device_key}`` — while the browser publishes only
# ``i2cScanAll``/``i2cProbe`` on ``{user}/ws-w2b/{device_key}`` and listens on
# ``{user}/ws-b2w`` for ``{deviceId, action: checkin|i2cScanResults|error, args}``.
# A bridge (outside the controller) translates those to device protobuf. These
# stages drive that path with the job's own IO_USERNAME / IO_KEY secrets.
#
# The host is never a caller choice: the job profile stamps ``io_host`` /
# ``io_port`` from the job's broker (staging / dev-lan only) and the handlers
# refuse production. Auth / ACL / network failures log ``IO_INFRA_ERROR`` and
# raise WITHOUT a verdict line — "no verdict" is the infra signal every CI
# harness keys on.

#: Hosts the io_* stages refuse outright (live customer data). Staging
#: (io.adafruit.us) and dev-lan hosts are the only intended targets.
_IO_PRODUCTION_SUFFIXES = ("adafruit.com",)
#: Device / feed keys are interpolated into URL paths and MQTT topics.
_IO_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
#: io_ws_expect may only subscribe below these per-user prefixes.
_IO_WS_TOPIC_RE = re.compile(r"^ws-(b2w|r2b)(/#|/[A-Za-z0-9][A-Za-z0-9_.-]{0,127})?$")
#: ws-r2b carries the Rails-emitted component lifecycle; everything else is b2w.
_IO_R2B_ACTIONS = frozenset({
    "addComponent", "addMultiComponent", "modifyComponent", "modifyMultiComponent",
    "removeComponent", "value",
})
_IO_HTTP_INFRA_STATUSES = frozenset({401, 403, 429})


class _IoStepFailed(Exception):
    """Carries an io_ws_expect guarded step's failure past the MQTT infra handler."""

    def __init__(self, inner: Exception) -> None:
        super().__init__(str(inner))
        self.inner = inner


@dataclass
class _IoTarget:
    host: str
    mqtt_port: int
    api_base: str
    username: str
    key: str


def _io_infra(ctx: BenchContext, stage_type: str, kind: str, detail: str) -> StageError:
    """Log an ``IO_INFRA_ERROR`` and build the (masked) StageError to raise."""
    detail = mask_values(detail, ctx._secret_values())
    ctx.log_line(f"IO_INFRA_ERROR stage={stage_type} kind={kind} detail={detail}")
    return StageError(f"{stage_type}: infra error ({kind}), not a test verdict: {detail}")


def _io_label(stage: dict[str, Any]) -> str:
    """`` label=<l>`` for an io_* stage's log lines, or "" when it has none.

    Echoed in IO_API_VERDICT / IO_WS_PUBLISH / IO_WS_VERDICT / IO_INFRA_ERROR so
    a suite can tie each verdict to the probe that produced it.
    """
    label = stage.get("label")
    if label is None:
        return ""
    if not isinstance(label, str) or not _IO_KEY_RE.match(label):
        raise StageError(
            f"{stage.get('type')}: label must match [A-Za-z0-9][A-Za-z0-9_.-]* (got {label!r})"
        )
    return f" label={label}"


def _io_target(stage: dict[str, Any], ctx: BenchContext) -> _IoTarget:
    """Resolve the IO host + credentials for an io_* stage.

    Credentials come ONLY from the job secrets; the host from the stage's
    profile-stamped ``io_host`` (``io_api_base`` may change scheme/port, never the
    host, so the key can't be pointed elsewhere).
    """
    stype = str(stage.get("type"))
    host = str(stage.get("io_host") or "").strip().lower()
    if not host or any(c in host for c in "/@?# \r\n"):
        raise StageError(
            f"{stype}: needs io_host (set by broker=staging|dev-lan on the job, "
            "or explicitly on a raw firmware-bench stage)"
        )
    if any(host == s or host.endswith("." + s) for s in _IO_PRODUCTION_SUFFIXES):
        raise StageError(f"{stype}: refusing production IO host {host!r}; use staging or dev-lan")
    for forbidden in ("io_username", "io_key", "username", "key", "password"):
        if forbidden in stage:
            raise StageError(f"{stype}: credentials come from job secrets, not stage {forbidden!r}")
    username = (ctx.secrets or {}).get("IO_USERNAME", "")
    key = (ctx.secrets or {}).get("IO_KEY", "")
    if not username or not key:
        raise StageError(f"{stype}: job secrets must supply IO_USERNAME and IO_KEY")
    if not _IO_KEY_RE.match(username):
        raise StageError(f"{stype}: IO_USERNAME is not a valid IO username")
    api_base = str(stage.get("io_api_base") or f"https://{host}").rstrip("/")
    m = re.match(r"^(https?)://([^/:@?#\s]+)(:\d{1,5})?$", api_base)
    if not m or m.group(2).lower() != host:
        raise StageError(f"{stype}: io_api_base must be http(s)://{host}[:port]")
    if host.endswith("adafruit.us") and (m.group(1) != "https" or stage.get("tls") is False):
        raise StageError(f"{stype}: staging IO ({host}) must use https and MQTT TLS")
    return _IoTarget(
        host=host,
        mqtt_port=int(stage.get("io_port") or 8883),
        api_base=api_base,
        username=username,
        key=key,
    )


def _io_device_key(stage: dict[str, Any], ctx: BenchContext, *, required: bool) -> str:
    key = str(stage.get("device_key") or ctx.io_device_key or "")
    if not key:
        if required:
            raise StageError(
                f"{stage.get('type')}: no device key — set device_key, or capture one "
                "with an earlier io_ws_expect action=checkin"
            )
        return ""
    if not _IO_KEY_RE.match(key):
        raise StageError(f"{stage.get('type')}: invalid device_key {key!r}")
    return key


def _io_http_client(api_base: str, io_key: str) -> httpx.AsyncClient:
    """IO REST client (test seam: monkeypatch to inject an httpx.MockTransport)."""
    return httpx.AsyncClient(
        base_url=api_base,
        headers={"X-AIO-Key": io_key, "Accept": "application/json"},
        timeout=httpx.Timeout(20.0),
    )


def _io_mqtt_client(target: _IoTarget, *, tls: bool) -> Any:
    """IO MQTT client (test seam). TLS when the port is 8883 (or ``tls: true``)."""
    import ssl

    import aiomqtt

    return aiomqtt.Client(
        hostname=target.host,
        port=target.mqtt_port,
        username=target.username,
        password=target.key,
        tls_context=ssl.create_default_context() if tls else None,
        timeout=15,
    )


def _io_tls(stage: dict[str, Any], target: _IoTarget) -> bool:
    tls = stage.get("tls")
    return target.mqtt_port == 8883 if tls is None else bool(tls)


def _io_mqtt_infra_kind(exc: Exception) -> str:
    rc = getattr(exc, "rc", None)
    value = getattr(rc, "value", rc)
    # CONNACK 4 = bad username/password, 5 = not authorized (v3.1.1); v5 0x86/0x87.
    return "auth" if value in (4, 5, 0x86, 0x87) else "network"


async def _io_subscribe(
    client: Any, topic: str, ctx: BenchContext, stype: str, *, required: bool = True
) -> bool:
    """Subscribe and check the SUBACK; a 0x80 grant is an ACL denial (infra)."""
    granted = await client.subscribe(topic, qos=1)
    codes = [getattr(g, "value", g) for g in (granted or [])]
    if any(isinstance(c, int) and c >= 0x80 for c in codes):
        if required:
            raise _io_infra(ctx, stype, "acl", f"subscribe to {topic} refused (SUBACK {codes})")
        ctx.log_line(f"{stype}: subscribe to {topic} refused (SUBACK {codes}); continuing")
        return False
    return True


def _io_error_topics(user: str) -> list[str]:
    # Adafruit IO reports rejected publishes/subscribes and rate limits here.
    return [f"{user}/errors", f"{user}/throttle"]


def _io_parse_frame(payload: Any) -> Any:
    raw = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload)
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _io_lookup(obj: Any, path: str) -> tuple[bool, Any]:
    """Resolve a dotted path (``args.results.0.found``) into nested JSON."""
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return False, None
    return True, cur


def _io_contains(actual: Any, expected: Any) -> bool:
    if isinstance(actual, list):
        wanted = expected if isinstance(expected, list) else [expected]
        return all(w in actual for w in wanted)
    if isinstance(actual, str) and isinstance(expected, str):
        return expected in actual
    return bool(actual == expected)


def _io_frame_matches(
    frame: Any, topic: str, stage: dict[str, Any], device_key: str
) -> bool:
    if not isinstance(frame, dict):
        return False
    action = stage.get("action")
    if action and frame.get("action") != action:
        return False
    if device_key and stage.get("match_device", True):
        # b2w frames carry deviceId; r2b/per-device topics carry the key in the topic.
        args = frame.get("args")
        ids = {frame.get("deviceId"), args.get("deviceId") if isinstance(args, dict) else None}
        if device_key not in ids and not topic.endswith("/" + device_key):
            return False
    for path, want in (stage.get("match") or {}).items():
        ok, got = _io_lookup(frame, path)
        if not ok or got != want:
            return False
    for path, want in (stage.get("match_contains") or {}).items():
        ok, got = _io_lookup(frame, path)
        if not ok or not _io_contains(got, want):
            return False
    return True


def _io_short(obj: Any, limit: int = 600) -> str:
    text = obj if isinstance(obj, str) else json.dumps(obj, separators=(",", ":"))
    return text if len(text) <= limit else text[:limit] + "…"


def _io_batch_body(batch: Any, device_key: str, stype: str) -> dict[str, Any]:
    """Validate an io_api_component ``batch`` and prefix bare keys with the device key."""
    sections = ("create", "update", "destroy")
    if not isinstance(batch, dict) or not any(batch.get(k) for k in sections):
        raise StageError(f"{stype}: batch needs a non-empty create, update or destroy list")
    unknown = set(batch) - {"create", "update", "destroy"}
    if unknown:
        raise StageError(f"{stype}: batch has unknown sections {sorted(unknown)}")

    def full(key: Any) -> str:
        key = str(key or "")
        if not key or not all(_IO_KEY_RE.match(p) for p in key.split(".")):
            raise StageError(f"{stype}: invalid batch feed key {key!r}")
        return key if "." in key else f"{device_key}.{key}"

    out: dict[str, Any] = {}
    for section in ("create", "update"):
        feeds = batch.get(section) or []
        if not isinstance(feeds, list) or not all(isinstance(f, dict) for f in feeds):
            raise StageError(f"{stype}: batch.{section} must be a list of feed objects")
        if feeds:
            out[section] = [{**f, "key": full(f.get("key"))} for f in feeds]
    destroy = batch.get("destroy") or []
    if not isinstance(destroy, list):
        raise StageError(f"{stype}: batch.destroy must be a list of feed keys")
    if destroy:
        out["destroy"] = [full(k) for k in destroy]
    return out


async def _stage_io_api_component(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Create / update / delete a WipperSnapper v2 component feed via the IO REST API.

    The bench equivalent of the IO wizard's save / edit / delete:
    ``POST|PUT|DELETE {api}/api/v2/{IO_USERNAME}/groups/{device_key}/feeds[/{feed_key}]``
    with ``X-AIO-Key`` from the job secrets. Rails then emits the matching
    ``ws-r2b`` add/modify/remove frame (assert it by wrapping this stage as the
    ``step`` of an ``io_ws_expect``).

    ``action: batch`` is the wizard's multi-sensor (I2C) path instead:
    ``POST {api}/api/v2/{IO_USERNAME}/feeds/batch`` with
    ``{"batch": {"create": [feed...], "update": [feed...], "destroy": [key...]}}``.
    Rails emits ``addMultiComponent`` (create only), ``removeComponent`` (destroy
    only) or ``modifyMultiComponent`` (anything else). Bare feed keys are prefixed
    with ``{device_key}.``, which the endpoint requires.

    Params:
      action        create (default) | update | delete | batch
      device_key    group key; else the key captured by io_ws_expect checkin
      feed_key      update/delete target; else the key the last create returned
      feed          the ``{"name":..., "wipper_pin_info": {...}}`` body (create/update)
      batch         the create/update/destroy lists (batch)
      expect_status int or list; default any 2xx
      soft          log the verdict but don't fail on an unexpected status

    Emits ``IO_API_VERDICT status=<http> key=<feed key> action=<a>``; 401/403/429
    and network errors are ``IO_INFRA_ERROR`` (no verdict).
    """
    lbl = _io_label(stage)
    stype = "io_api_component" + lbl
    target = _io_target(stage, ctx)
    action = str(stage.get("action", "create")).lower()
    if action not in ("create", "update", "delete", "batch"):
        raise StageError(
            f"{stype}: action must be create, update, delete or batch (got {action!r})"
        )
    device_key = _io_device_key(stage, ctx, required=True)
    path = f"/api/v2/{target.username}/groups/{device_key}/feeds"
    feed_key = ""
    if action == "batch":
        path = f"/api/v2/{target.username}/feeds/batch"
        body_batch = _io_batch_body(stage.get("batch"), device_key, stype)
        feed_key = ",".join(
            f["key"] for f in body_batch.get("create", []) + body_batch.get("update", [])
        ) or ",".join(body_batch.get("destroy", []))
    elif action != "create":
        feed_key = str(stage.get("feed_key") or ctx.io_feed_key or "")
        if not feed_key or not _IO_KEY_RE.match(feed_key):
            raise StageError(f"{stype}: {action} needs a valid feed_key (or an earlier create)")
        path += f"/{feed_key}"
    body: dict[str, Any] | None = None
    if action == "batch":
        body = {"batch": body_batch}
    elif action != "delete":
        feed = stage.get("feed")
        if not isinstance(feed, dict) or not feed:
            raise StageError(f"{stype}: {action} needs a 'feed' object (name, wipper_pin_info)")
        body = {"feed": feed}
    method = {"create": "POST", "update": "PUT", "delete": "DELETE", "batch": "POST"}[action]
    ctx.log_line(f"{stype}: {method} {target.api_base}{path}")
    try:
        async with _io_http_client(target.api_base, target.key) as client:
            resp = await client.request(method, path, json=body)
    except httpx.HTTPError as exc:
        raise _io_infra(ctx, stype, "network", f"{method} {path}: {exc!r}") from exc

    text = mask_values(resp.text or "", ctx._secret_values())
    if resp.status_code in _IO_HTTP_INFRA_STATUSES:
        kind = "throttle" if resp.status_code == 429 else "auth"
        raise _io_infra(
            ctx, stype, kind, f"{method} {path} → HTTP {resp.status_code}: {_io_short(text, 300)}"
        )
    data: Any = None
    try:
        data = resp.json()
    except ValueError:
        data = None
    if action == "create" and isinstance(data, dict) and data.get("key"):
        feed_key = str(data["key"])
        ctx.io_feed_key = feed_key
    elif action == "delete" and resp.is_success and ctx.io_feed_key == feed_key:
        ctx.io_feed_key = ""
    expect = stage.get("expect_status")
    if expect is None:
        ok = resp.is_success
    else:
        allowed = expect if isinstance(expect, list) else [expect]
        ok = resp.status_code in {int(s) for s in allowed}
    ctx.log_line(
        f"IO_API_VERDICT{lbl} status={resp.status_code} key={feed_key} action={action} "
        f"ok={'true' if ok else 'false'}"
    )
    ctx.log_line(f"{stype}: response body: {_io_short(text)}")
    if not ok and not stage.get("soft", False):
        raise StageError(
            f"{stype}: {method} {path} returned HTTP {resp.status_code} "
            f"(expected {expect if expect is not None else '2xx'})"
        )


async def _stage_io_ws_publish(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Publish a JSON frame to ``{IO_USERNAME}/ws-w2b/{device_key}`` over IO MQTT.

    The bench equivalent of the IO UI's scan / probe buttons, e.g.
    ``{"action":"i2cProbe","targets":[{"sda":41,"scl":40}],"addresses":[118]}`` or
    ``{"action":"i2cScanAll","sda":41,"scl":40}``. TLS on 8883.

    Params: ``payload`` (JSON object with an ``action``), ``device_key``,
    ``qos`` (1), ``errors_window_s`` (1.0 — how long to watch ``{user}/errors``
    for an ACL rejection after the publish). Assert the reply by wrapping this
    stage as the ``step`` of an ``io_ws_expect``.

    Emits ``IO_WS_PUBLISH published=true topic=<t> bytes=<n> action=<a>``.
    """
    lbl = _io_label(stage)
    stype = "io_ws_publish" + lbl
    target = _io_target(stage, ctx)
    payload = stage.get("payload")
    if not isinstance(payload, dict) or not payload.get("action"):
        raise StageError(f"{stype}: payload must be a JSON object with an 'action'")
    device_key = _io_device_key(stage, ctx, required=True)
    topic = f"{target.username}/ws-w2b/{device_key}"
    data = json.dumps(payload, separators=(",", ":")).encode()
    window = float(stage.get("errors_window_s", 1.0))
    try:
        async with _io_mqtt_client(target, tls=_io_tls(stage, target)) as client:
            watching = []
            for t in _io_error_topics(target.username):
                if await _io_subscribe(client, t, ctx, stype, required=False):
                    watching.append(t)
            await client.publish(topic, data, qos=int(stage.get("qos", 1)))
            ctx.log_line(
                f"IO_WS_PUBLISH{lbl} published=true topic={topic} bytes={len(data)} "
                f"action={payload['action']}"
            )
            if watching and window > 0:
                err = await _io_next_message(client, window)
                if err is not None:
                    raise _io_infra(
                        ctx, stype, "acl",
                        f"broker reported on {err[0]}: {_io_short(err[1], 300)}",
                    )
    except StageError:
        raise
    except Exception as exc:  # noqa: BLE001 — any MQTT/TLS/socket failure is infra
        raise _io_infra(ctx, stype, _io_mqtt_infra_kind(exc), f"{topic}: {exc!r}") from exc
    ctx.log_line(f"{stype}: payload {_io_short(payload)}")


async def _io_next_message(client: Any, timeout: float) -> tuple[str, Any] | None:
    """Next ``(topic, parsed payload)`` within ``timeout`` seconds, else None."""
    try:
        msg = await asyncio.wait_for(anext(aiter(client.messages)), timeout)
    except (TimeoutError, StopAsyncIteration):
        return None
    return str(msg.topic), _io_parse_frame(msg.payload)


async def _stage_io_ws_expect(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Wait for a matching JSON frame on ``ws-b2w`` / ``ws-r2b`` (real IO stack).

    Subscribes FIRST (SUBACK checked), then runs the optional guarded ``step``
    (any stage — usually ``io_ws_publish``, ``io_api_component`` or
    ``power_cycle``), then waits up to ``timeout_s`` (default 5, the IO UI's
    staging scan budget) for a frame whose ``action`` and fields match. Also
    watches ``{user}/errors`` / ``{user}/throttle``: a hit there is infra.

    Params:
      action          e.g. checkin | i2cScanResults | error | addComponent | ...
      topics          suffixes under ``{user}/``: ws-b2w, ws-b2w/#, ws-b2w/<key>,
                      ws-r2b/#, ws-r2b/<key>. Default: ws-r2b/<key|#> for the
                      component actions, else [ws-b2w, ws-b2w/#].
      match           {dotted.path: value} exact-equality checks
      match_contains  {dotted.path: value} list-contains / substring checks
      match_device    require deviceId (or topic) == device key when known (true)
      step            a nested stage run after subscribing
      timeout_s       budget from just before ``step`` to the match (5; give a
                      checkin around a power_cycle e.g. 120)
      soft (false)

    A matched ``checkin`` with no device key yet captures ``deviceId`` into the
    job context for later io_* stages. Emits
    ``IO_WS_VERDICT matched=true|false action=<a> topic=<t>``.
    """
    lbl = _io_label(stage)
    stype = "io_ws_expect" + lbl
    target = _io_target(stage, ctx)
    action = str(stage.get("action") or "")
    device_key = _io_device_key(stage, ctx, required=False)
    suffixes = stage.get("topics")
    if suffixes is None:
        suffixes = (
            [f"ws-r2b/{device_key or '#'}"] if action in _IO_R2B_ACTIONS
            else ["ws-b2w", "ws-b2w/#"]
        )
    if isinstance(suffixes, str):
        suffixes = [suffixes]
    if not suffixes or any(not _IO_WS_TOPIC_RE.match(str(s)) for s in suffixes):
        raise StageError(
            f"{stype}: topics must be ws-b2w[/#|/<key>] or ws-r2b[/#|/<key>] (got {suffixes!r})"
        )
    topics = [f"{target.username}/{s}" for s in suffixes]
    error_topics = _io_error_topics(target.username)
    timeout = float(stage.get("timeout_s", 5.0))
    step = stage.get("step")
    if step is not None and (not isinstance(step, dict) or step.get("type") not in STAGE_HANDLERS):
        raise StageError(f"{stype}: step must be a known stage object")
    loop = asyncio.get_running_loop()
    matched: tuple[str, Any] | None = None
    seen = 0
    started = elapsed = 0.0
    try:
        async with _io_mqtt_client(target, tls=_io_tls(stage, target)) as client:
            # Subscribing to both b2w variants is how we learn which one carries
            # traffic, so one ACL-denied variant is logged, not fatal; all denied is.
            granted = [
                t for t in topics if await _io_subscribe(client, t, ctx, stype, required=False)
            ]
            if not granted:
                raise _io_infra(ctx, stype, "acl", f"every subscribe refused: {', '.join(topics)}")
            for t in error_topics:
                await _io_subscribe(client, t, ctx, stype, required=False)
            ctx.log_line(
                f"{stype}: subscribed {', '.join(granted)}; waiting <={timeout:g}s "
                f"for action={action or '*'}"
            )
            # The budget starts BEFORE the guarded step (publish → reply, like the
            # IO UI's scan timer), so a checkin timeout must cover a power_cycle.
            started = loop.time()
            deadline = started + timeout
            if step is not None:
                ctx.log_line(f"{stype}: running guarded step {step['type']}")
                try:
                    _note_reset(step, ctx)
                    try:
                        await STAGE_HANDLERS[step["type"]](step, ctx)
                    finally:
                        _finish_reset(step, ctx)
                except Exception as exc:  # noqa: BLE001 — re-raised unchanged below
                    raise _IoStepFailed(exc) from exc
            messages = aiter(client.messages)
            while matched is None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    msg = await asyncio.wait_for(anext(messages), remaining)
                except (TimeoutError, StopAsyncIteration):
                    break
                mtopic = str(msg.topic)
                if getattr(msg, "retain", False):
                    continue  # a stale retained frame (e.g. last boot's checkin) proves nothing
                frame = _io_parse_frame(msg.payload)
                if mtopic in error_topics:
                    raise _io_infra(
                        ctx, stype, "acl" if mtopic.endswith("/errors") else "throttle",
                        f"broker reported on {mtopic}: {_io_short(frame, 300)}",
                    )
                seen += 1
                ctx.log_line(f"{stype}: frame on {mtopic}: {_io_short(frame, 300)}")
                if _io_frame_matches(frame, mtopic, stage, device_key):
                    matched = (mtopic, frame)
                    elapsed = loop.time() - started
    except _IoStepFailed as failed:
        raise failed.inner from None  # the guarded step's own error, not IO infra
    except StageError:
        raise
    except Exception as exc:  # noqa: BLE001 — any MQTT/TLS/socket failure is infra
        raise _io_infra(
            ctx, stype, _io_mqtt_infra_kind(exc), f"{', '.join(topics)}: {exc!r}"
        ) from exc

    if matched is not None:
        mtopic, frame = matched
        if frame.get("action") == "checkin" and not ctx.io_device_key:
            args = frame.get("args")
            nested = args.get("deviceId") if isinstance(args, dict) else None
            captured = str(frame.get("deviceId") or nested or "")
            if _IO_KEY_RE.match(captured):
                ctx.io_device_key = captured
                ctx.log_line(f"IO_DEVICE_KEY key={captured} (from checkin deviceId)")
        ctx.log_line(
            f"IO_WS_VERDICT{lbl} matched=true action={action or '*'} topic={mtopic} "
            f"elapsed_s={elapsed:.2f}"
        )
        ctx.log_line(f"{stype}: matched frame {_io_short(frame)}")
        return
    ctx.log_line(
        f"IO_WS_VERDICT{lbl} matched=false action={action or '*'} topic={','.join(topics)} "
        f"frames_seen={seen} elapsed_s={timeout:.2f}"
    )
    if not stage.get("soft", False):
        raise StageError(
            f"{stype}: no {action or 'matching'} frame on {', '.join(topics)} "
            f"within {timeout:g}s ({seen} other frames seen)"
        )


# --------------------------------------------------------------------------- #
# bridge_rescue: drive a bridge-hosted DUT through its bridge's own API         #
# --------------------------------------------------------------------------- #

_BRIDGE_CONSOLE_KEYS = ("dtr", "rts", "max_bytes", "port")


async def _stage_bridge_rescue(stage: dict[str, Any], ctx: BenchContext) -> None:
    """Rescue/flash a bridge-hosted DUT through the bridge (no USB/IP attach).

    ``action``: ``info`` | ``console`` | ``reset`` (``mode``) | ``esp_info`` |
    ``esp_flash`` | ``picoboot_info`` | ``picoboot_load`` | ``samba_info`` |
    ``samba_flash`` | ``uf2_copy``. The DUT's busid is its ``hub_port_path``; the
    bridge is its hub host. Before anything is sent the bridge's live
    ``GET /api/capabilities`` must offer the matching feature (``flash_esp``,
    ``console``, ... at version >= 1); a pre-1.0 bridge is refused whatever
    firmware it runs. The bridge refuses rescue while the device is imported
    over USB/IP, so jobs made only of these stages never attach it. Never
    touches hub port power. See adapters/bridge_rescue.py.
    """
    import uuid
    from pathlib import Path

    from hil_controller.adapters.bridge_capabilities import fetch_capabilities
    from hil_controller.adapters.bridge_rescue import (
        FILE_ACTIONS,
        BridgeRescueClient,
        check_staging_room,
        gate,
        job_body,
        staged_name,
    )
    from hil_controller.hosts.esp_bridge import bridge_client_of

    action = str(stage.get("action") or "")
    client = bridge_client_of(ctx.hub_transport)
    if client is None:
        raise StageError("bridge_rescue: the DUT's hub host is not an esp-usbip-bridge")
    busid = str(ctx.device.get("hub_port_path") or "")
    if not busid:
        raise StageError("bridge_rescue: the device has no hub_port_path (its busid on the bridge)")
    try:
        caps = await fetch_capabilities(client)
    except EspBridgeError as exc:
        raise StageError(f"bridge_rescue: capabilities check failed: {exc}") from exc
    mode = str(stage.get("mode") or "")
    if action == "reset" and not mode:
        raise StageError("bridge_rescue reset: 'mode' is required")
    why = gate(caps, action, mode=mode)
    if why:
        raise StageError(f"bridge_rescue {action}: {why}")
    rescue = BridgeRescueClient(client, busid)
    ctx.log_line(
        f"bridge_rescue: {action} on {busid} via {client.base_url} "
        f"(api {caps.api_version}, fw {caps.fw_version})"
    )
    staged = ""
    result: Any = None
    try:
        if action == "info":
            result = await rescue.info()
        elif action == "reset":
            result = await rescue.reset(mode, port=stage.get("port"), wait_ms=stage.get("wait_ms"))
        elif action == "console":
            extra = {k: stage[k] for k in _BRIDGE_CONSOLE_KEYS if stage.get(k) is not None}
            result = await rescue.console(
                serial_baud=int(stage.get("serial_baud", 115200)),
                pokes=stage.get("pokes") or ["enter"],
                settle_s=float(stage.get("settle_s", 1.0)),
                capture_s=float(stage.get("capture_s", 3.0)),
                **extra,
            )
        else:
            if action in FILE_ACTIONS:
                path = str(stage.get("path") or ctx.local_firmware_path or "")
                if not path:
                    raise StageError(f"bridge_rescue {action}: no firmware file for this job")
                try:
                    data = Path(path).read_bytes()
                except OSError as exc:
                    raise StageError(f"bridge_rescue {action}: cannot read {path}: {exc}") from exc
                room = check_staging_room(caps, len(data))
                if room:
                    raise StageError(f"bridge_rescue {action}: {room}")
                staged = staged_name(uuid.uuid4().hex, path)
                ctx.log_line(f"bridge_rescue: staging {len(data)} bytes as {staged}")
                await rescue.stage_file(staged, data)
            suffix, body = job_body(action, stage, staged)
            job_id = await rescue.start_job(suffix, body)
            ctx.log_line(f"bridge_rescue: bridge job {job_id} ({suffix})")
            state = await rescue.wait_job(
                job_id,
                timeout_s=float(stage.get("timeout_s", 600)),
                on_line=lambda ln: ctx.log_line(f"bridge job {job_id}: {ln}"),
            )
            result = state.get("result")
            if state.get("state") != "done":
                raise StageError(
                    f"bridge_rescue {action}: bridge job {job_id} {state.get('state')}: "
                    f"{state.get('error') or 'no error text'}"
                )
    except EspBridgeError as exc:
        hint = ""
        if exc.status == 409:
            hint = (
                " (the bridge refuses rescue while a USB/IP client has the device imported "
                "or a capture/job holds it: detach it first)"
            )
        raise StageError(f"bridge_rescue {action}: {exc}{hint}") from exc
    finally:
        if staged:
            await rescue.delete_file(staged)

    text = json.dumps(result, indent=2, sort_keys=True, default=str) if result is not None else ""
    ctx.transcript.append(
        {
            "at": _now_iso(),
            "cmd": f"[bridge_rescue {action} {busid}]",
            "exit": 0,
            "stdout": text[:20000],
            "stderr": "",
        }
    )
    if action == "console" and isinstance(result, dict):
        classification = str(result.get("classification") or "other")
        out = str(result.get("text") or "")
        nbytes = int(result.get("bytes") or len(out.encode("utf-8", errors="replace")))
        if ctx.probe_log_path:
            try:
                with open(ctx.probe_log_path, "a", encoding="utf-8") as fh:
                    fh.write(
                        f"===== bridge console [{_now_iso()}] busid={busid} "
                        f"classification={classification} bytes={nbytes} =====\n{out}\n"
                    )
            except OSError as exc:
                ctx.log_line(f"bridge_rescue: WARNING probe asset write failed: {exc}")
        ctx.log_line(
            f"SERIAL_PROBE_VERDICT classification={classification} bytes={nbytes} via=bridge"
        )
        expect = stage.get("expect")
        if expect:
            patterns = [str(p) for p in (expect if isinstance(expect, list) else [expect])]
            if not any(re.search(p, out) for p in patterns):
                raise StageError(
                    f"bridge_rescue console: none of {patterns} matched "
                    f"(classification={classification})"
                )
    else:
        ctx.log_line(f"bridge_rescue: {action} result: {text[:2000]}")
    ctx.log_line(f"BRIDGE_RESCUE_VERDICT action={action} busid={busid} ok=true")


STAGE_HANDLERS: dict[str, Handler] = {
    "write_circuitpython": write_circuitpython,
    "assert_serial": assert_serial,
    "serial_checkpoint": serial_checkpoint,
    "diagnose": _stage_diagnose,
    "inject_pixelwrite": _stage_inject_pixelwrite,
    "inject_i2c_probe": _stage_inject_i2c_probe,
    "inject_protobuf": _stage_inject_protobuf,
    "capture_display": _stage_capture_display,
    "inject_i2c_scan_v1": _stage_inject_i2c_scan_v1,
    "inject_i2c_settings": _stage_inject_i2c_settings,
    "select_i2c_strand": _stage_select_i2c_strand,
    "isolate_i2c_strand": _stage_isolate_i2c_strand,
    "verify_checkin": _stage_verify_checkin,
    "enter_bootloader": _stage_enter_bootloader,
    "bootloader_touch": _stage_bootloader_touch,
    "erase": _stage_erase,
    "launch_protomq": _stage_launch_protomq,
    "flash": _stage_flash,
    "verify": _stage_verify,
    "start_serial_log": _stage_start_serial_log,
    "power_cycle": _stage_power_cycle,
    "write_secrets_msc": _stage_write_secrets_msc,
    "write_secrets_littlefs": _stage_write_secrets_littlefs,
    "print_boot_log": _stage_print_boot_log,
    "io_api_component": _stage_io_api_component,
    "io_ws_publish": _stage_io_ws_publish,
    "io_ws_expect": _stage_io_ws_expect,
    # board rescue (docs/notes/board-rescue.md)
    "serial_probe": _stage_serial_probe,
    "enter_bootsel": _stage_enter_bootsel,
    "picotool_rescue": _stage_picotool_rescue,
    "esptool_rescue": _stage_esptool_rescue,
    "bossac_rescue": _stage_bossac_rescue,
    # on-bridge rescue for esp-usbip-bridge DUTs (adapters/bridge_rescue.py)
    "bridge_rescue": _stage_bridge_rescue,
}


#: A sensible default cycle for a combined ``.bin`` at 0x0: enter the ROM, then
#: stay in it across erase→flash→verify (every step ``--before no_reset`` so the
#: native-USB JTAG doesn't drop out between steps), then cold-boot. The UI seeds
#: its per-stage toggles from this; the API may send any list.
DEFAULT_FLASH_STAGES: list[dict[str, Any]] = [
    {"type": "enter_bootloader"},
    {"type": "erase", "before": "no_reset", "after": "no_reset"},
    {"type": "flash", "offset": "0x0", "before": "no_reset", "after": "no_reset"},
    {"type": "verify", "before": "no_reset", "after": "no_reset"},
    {"type": "power_cycle"},
]


#: Default cycle for a SAM (SAMD51) board — **UF2-MSC primary**. The firmware is a
#: ``.uf2`` (the WipperSnapper release asset), so the cycle is: 1200-baud
#: double-tap into the UF2 bootloader, **erase the app region** (``bossac --erase``
#: over the bootloader's SAM-BA CDC), copy the .uf2 onto the bootloader MSC drive
#: (the bootloader writes flash + resets into the app), then a clean power-cycle
#: (which also triggers the injected ``print_boot_log``). The erase is NOT
#: optional: a copy that silently no-ops (e.g. onto the wrong drive) used to leave
#: STALE firmware booting and reporting a false PASS — blanking the app first means
#: a failed flash drops back to the bootloader instead. A firmware-bench job for
#: the PyPortal/Titano sends this as ``params.stages`` (or relies on the device's
#: ``flasher: uf2-msc``).
SAMD51_FLASH_STAGES: list[dict[str, Any]] = [
    {"type": "enter_bootloader", "flasher": "uf2-msc"},
    {"type": "erase", "flasher": "uf2-msc"},
    {"type": "flash", "flasher": "uf2-msc"},
    {"type": "power_cycle"},
]

#: Alternative SAM cycle using the Adafruit/Arduino-fork ``bossac`` (NOT Debian's,
#: whose SAMD51 write applet is broken). Needs a ``.bin`` at 0x4000 (BossacFlasher
#: coerces a 0 offset up to app_offset as a backstop). One ``bossac -e -w -v -b -R``
#: does erase + write + verify + boot-from-flash + reset.
SAMD51_BOSSAC_FLASH_STAGES: list[dict[str, Any]] = [
    {"type": "enter_bootloader", "flasher": "bossac"},
    {"type": "flash", "flasher": "bossac", "offset": "0x4000"},
    {"type": "power_cycle"},
]


#: Default cycle for an RP2040/RP2350 (``flasher: picotool`` or an RP2/Pico model):
#: BOOTSEL entry (solenoid press when ``bootsel_channel`` is mapped, otherwise a
#: 1200-baud touch), ``picotool load -v -x`` of the staged image, then a cold
#: boot. ``require_port: false`` because a board in BOOTSEL has no CDC node.
RP2_FLASH_STAGES: list[dict[str, Any]] = [
    {"type": "enter_bootsel"},
    {"type": "picotool_rescue", "action": "load", "require_port": False},
    {"type": "power_cycle"},
]


#: Espressif parts whose names contain "pico": the TinyPICO boards and the
#: ESP32-PICO-D4 / -V3 system-in-package modules.
_ESPRESSIF_PICO = re.compile(r"tinypico|esp32|esp8266|\bpico-(?:d4|v3)")
#: Raspberry Pi RP2 hints: the chip names, arduino-pico targets (rpipico,
#: rpipicow, rpipico2w) and "pico" as a whole word ("Pico W", "Pico 2",
#: mcu-pico-w-..., and the run-together PicoW / pico2w), never inside another word.
_RP2_HINT = re.compile(r"rp2040|rp2350|rpipico|(?<![a-z0-9])pico(?:2?w)?(?![a-z])")


def _is_rp2(device: dict[str, Any]) -> bool:
    flasher = str(device.get("flasher") or "").strip().lower()
    if flasher == "picotool":
        return True
    if flasher:
        return False  # an explicit non-picotool flasher wins over name hints
    text = " ".join(str(device.get(k) or "") for k in ("build_target", "model", "id")).lower()
    if _ESPRESSIF_PICO.search(text):
        return False  # TinyPICO / ESP32-PICO-D4 are Espressif, not RP2
    return bool(_RP2_HINT.search(text))


def default_stages_for(device: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The flash cycle a firmware-bench job runs when it sends no ``params.stages``.

    Picked from the device's ``flasher`` (and, for RP2 boards with no flasher
    row, the model / build target): ``uf2-msc`` -> :data:`SAMD51_FLASH_STAGES`,
    ``bossac`` -> :data:`SAMD51_BOSSAC_FLASH_STAGES`, ``picotool`` / RP2040 /
    RP2350 / Pico -> :data:`RP2_FLASH_STAGES`, anything else ->
    native-USB ESP32-S2 / ESP32-S3 (esptool or no flasher; chip from the
    model / build target, see :func:`~hil_controller.adapters.esp_native_usb.native_usb_family`)
    -> :func:`~hil_controller.adapters.esp_native_usb.native_usb_flash_stages`,
    anything else -> :data:`DEFAULT_FLASH_STAGES` (ESP32 esptool). Returns a fresh copy.
    """
    device = device or {}
    flasher = str(device.get("flasher") or "").strip().lower()
    if flasher == "uf2-msc":
        chosen = SAMD51_FLASH_STAGES
    elif flasher == "bossac":
        chosen = SAMD51_BOSSAC_FLASH_STAGES
    elif _is_rp2(device):
        chosen = RP2_FLASH_STAGES
    elif flasher in ("", "esptool") and native_usb_family(device):
        # Native-USB ESP32-S2/S3: 1200-baud touch entry, no-reset steps, one
        # watchdog reset at the end (an S2 flashes in a single esptool session).
        return native_usb_flash_stages(str(native_usb_family(device)))
    else:
        chosen = DEFAULT_FLASH_STAGES
    return [dict(s) for s in chosen]


#: Non-destructive board-rescue probe: attach serial capture, then poke the
#: console (wake → interrupt → wake) and classify what answers (REPL / safe
#: mode / boot banner / silent). Submit as ``params.stages`` on a firmware-bench
#: job with ``params.bare: true`` (keeps protomq out of the job) and
#: ``window_minutes: 0`` — no firmware upload needed. First step of any rescue:
#: probe before BOOTSEL, BOOTSEL before reflash.
RESCUE_PROBE_STAGES: list[dict[str, Any]] = [
    {"type": "start_serial_log"},
    {"type": "serial_probe", "pokes": ["enter", "ctrl_c", "enter"], "capture_s": 5},
]


def walk_stages(stages: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Yield every stage, including ones nested as an ``io_ws_expect`` ``step``.

    Every policy check (type validation, broker gating, routing stamps) must walk
    nested steps too, or a wrapper could smuggle a disallowed stage past it.
    """
    for stage in stages:
        yield stage
        step = stage.get("step") if isinstance(stage, dict) else None
        if isinstance(step, dict):
            yield from walk_stages([step])


#: esptool ``--after`` values that boot the app. An omitted ``after`` is
#: esptool's default, ``hard_reset``.
_BOOTING_AFTER = (None, "hard_reset", "watchdog_reset", "soft_reset")


def _check_verify_after_boot(stages: list[dict[str, Any]]) -> None:
    """Refuse a ``verify`` after an esptool write that already booted the app.

    The app runs between the two sessions and writes its own flash (NVS,
    filesystem) inside the image's range, so ``verify_flash`` then reports a
    digest mismatch for a good write (matrix 2026-12-09 job ce4d82f7: ``flash
    --after hard_reset`` then ``verify``). ``write_flash`` already hash-checks
    every segment ("Hash of data verified"), so drop the verify, or end the
    flash with ``after: no_reset`` and boot after the verify.
    ``allow_after_reset: true`` on the verify stage opts out.
    """
    booted_at: int | None = None
    for i, st in enumerate(stages):
        stype = st.get("type")
        esptool = str(st.get("flasher") or "esptool") == "esptool"
        write = (stype == "flash" and esptool) or (
            stype == "esptool_rescue" and st.get("action") == "write"
        )
        if write:
            after = st.get("after")
            after = None if after is None else str(after).strip().lower().replace("-", "_")
            booted_at = i if after in _BOOTING_AFTER else None
        elif stype == "verify" and booted_at is not None and not st.get("allow_after_reset"):
            raise StageError(
                f"stage {i} (verify) follows stage {booted_at} (flash), whose --after "
                f"{stages[booted_at].get('after') or 'hard_reset (esptool default)'} boots the "
                "app: the app writes its own flash before the verify reads it back, so "
                "verify_flash reports a digest mismatch for a good write. write_flash already "
                "hash-verifies each segment: drop the verify, or give the flash after: "
                "no_reset and boot after the verify (allow_after_reset: true on the verify "
                "to keep it anyway)"
            )


def validate_stages(stages: list[dict[str, Any]]) -> None:
    """Raise :class:`StageError` if any stage (or nested ``step``) has an unknown type.

    Called before a run starts so a typo'd stage fails fast at submit time
    rather than mid-flash. Also refuses a ``verify`` after a flash that booted
    the app (:func:`_check_verify_after_boot`).
    """
    _check_verify_after_boot([s for s in stages if isinstance(s, dict)])
    for i, stage in enumerate(stages):
        for inner in walk_stages([stage]):
            stype = inner.get("type") if isinstance(inner, dict) else None
            if stype not in STAGE_HANDLERS:
                raise StageError(
                    f"unknown bench stage type {stype!r} at index {i}; "
                    f"known: {sorted(STAGE_HANDLERS)}"
                )
            step = inner.get("step")
            if step is not None and (stype != "io_ws_expect" or not isinstance(step, dict)):
                raise StageError(f"stage {i}: 'step' is only valid as an object on io_ws_expect")
            if stype == "inject_protobuf" and inner.get("payload_json") is not None:
                from hil_controller.adapters.proto_send import reserved_key_path

                bad = reserved_key_path(inner["payload_json"])
                if bad:
                    raise StageError(
                        f"stage {i}: inject_protobuf {bad}: reserved key, not a protobuf field"
                    )
            if stype == "inject_protobuf" and inner.get("kind") in _DISPLAY_JSON_KINDS:
                # Display builder params are checkable before any hardware moves.
                from hil_controller.adapters.ws_display_json import (
                    DisplayParamError,
                    build_display_message,
                )

                p = dict(inner.get("params") or {})
                try:
                    build_display_message(
                        str(inner["kind"]).removeprefix("display_"), p,
                        proto=p.get("proto") or inner.get("proto"),
                        api=p.get("api") or inner.get("api"),
                    )
                except DisplayParamError as exc:
                    raise StageError(f"stage {i}: inject_protobuf {inner['kind']}: {exc}") from exc


async def run_stages(stages: list[dict[str, Any]], ctx: BenchContext) -> None:
    """Run each stage in order, logging progress. Aborts on the first failure.

    Refuses up front (before any stage touches the bench) when the DUT or any
    stage port parameter addresses one of the host's ``protected_usb_paths``.

    Power-OFF outcomes seen by the stages are learned into the device's
    ``power_control_effective`` (:mod:`hil_controller.power_learning`): an
    ineffective OFF always, a verified drop only while this job's broker is up
    (a drop seen before that may be the board rebooting by itself, not the
    switch working).
    """
    from hil_controller.power_learning import learn_power_control

    validate_stages(stages)
    _refuse_protected_usb_paths(stages, ctx)
    stages = await _adapt_for_uart_bridge(stages, ctx)
    await _preflight_esptool_after(stages, ctx)
    async with learn_power_control(
        ctx.db_path or None,
        str(ctx.device.get("id") or "") or None,
        source="job stage",
        accept_effective=lambda: bool(ctx.protomq_port),
        on_observe=ctx.note_power_outcome,
    ):
        await _run_stage_list(stages, ctx)


async def _preflight_esptool_after(stages: list[dict[str, Any]], ctx: BenchContext) -> None:
    """Refuse an ``after: watchdog_reset`` esptool stage on a host esptool older
    than 4.8 before the first stage runs (A-36 review): the old in-session check
    fired only after ``enter_bootloader`` and the erase, leaving the board erased
    in the ROM. One ``esptool version`` call per job, shared with the spelling probe.
    """
    afters = {
        str(s.get("after"))
        for s in stages
        if s.get("after") in ("watchdog_reset", "watchdog-reset")
        and str(s.get("flasher") or "esptool") == "esptool"
    }
    if not afters:
        return
    flasher = ctx.make_flasher("esptool")
    check = getattr(flasher, "require_after_mode", None)
    if check is None:
        return
    for after in sorted(afters):
        try:
            await check(after)
        except FlasherError as exc:
            raise StageError(f"preflight: {exc}") from exc


async def _run_stage_list(stages: list[dict[str, Any]], ctx: BenchContext) -> None:
    total = len(stages)
    try:
        for i, stage in enumerate(stages, start=1):
            stype = stage["type"]
            ctx.log_line(f"── stage {i}/{total}: {stype} ──")
            _note_reset(stage, ctx)
            try:
                if _needs_serial_released(stage):
                    async with _serial_released(ctx):
                        await STAGE_HANDLERS[stype](stage, ctx)
                else:
                    await STAGE_HANDLERS[stype](stage, ctx)
            finally:
                _finish_reset(stage, ctx)
        await _check_no_reset_after_checkin(ctx)
    finally:
        # Secrets-bearing images (LittleFS / firmware+secrets) never outlive the run.
        await _delete_secret_files(ctx)
        if ctx.checkin_recorder is not None:
            await ctx.checkin_recorder.stop()


def _needs_serial_released(stage: dict[str, Any]) -> bool:
    """Stages that open the DUT's port themselves (infra 5): ``esptool_rescue``
    and every ``uf2-msc`` stage (its 1200-baud touch must drop DTR)."""
    if stage.get("type") == "esptool_rescue":
        return True
    return stage.get("flasher") == "uf2-msc" and stage.get("type") in (
        "enter_bootloader", "erase", "flash",
    )


#: esptool stages whose ``before`` a UART-bridge board turns into default_reset.
_UART_RESET_STAGES = ("erase", "flash", "verify", "write_secrets_littlefs")


async def _adapt_for_uart_bridge(
    stages: list[dict[str, Any]], ctx: BenchContext
) -> list[dict[str, Any]]:
    """A UART-bridge board (CP210x / CH34x / FTDI) needs no touch and no probe.

    esptool's DTR/RTS reset (``--before default_reset``) puts its chip in the
    ROM at 115200 by itself. The native-USB route wasted ~2 min on eight
    1200-baud touches on the CH9102 Feather V2, then probed at 921600 with
    ``--after no_reset``, so every ``--before no_reset`` session after it got
    "No serial data received" (matrix 2026-12-09 job 62045d4b). So, for such a
    board: ``enter_bootloader`` (esptool) is skipped, and each esptool step's
    ``before: no_reset`` becomes ``default_reset``. ``entry: touch`` on the
    enter_bootloader stage or ``keep_before: true`` on a step opts out.
    """
    if ctx.native_usb_family or not any(
        _is_esptool(st) and st.get("type") in (*_UART_RESET_STAGES, "enter_bootloader")
        for st in stages
    ):
        return stages
    if not await _uart_bridge_dut(ctx):
        return stages
    ctx.uart_bridge = True
    out: list[dict[str, Any]] = []
    changed: list[str] = []
    for orig in stages:
        st = dict(orig)
        stype = st.get("type")
        if (
            stype == "enter_bootloader" and _is_esptool(st)
            and str(st.get("entry") or "auto").lower() != "touch"
        ):
            st["skip_uart_bridge"] = True
        elif (
            stype in _UART_RESET_STAGES and _is_esptool(st) and not st.get("keep_before")
            and str(st.get("before") or "").replace("-", "_") == "no_reset"
        ):
            st["before"] = "default_reset"
            changed.append(stype)
        out.append(st)
    ctx.log_line(
        "UART-bridge board: esptool's own DTR/RTS reset enters the ROM on every session "
        "(no 1200-baud touch, no probe)"
        + (f"; before: no_reset -> default_reset on {', '.join(changed)}" if changed else "")
    )
    return out


#: Serial lines that only appear when the DUT has rebooted: ROM banners, reset
#: reasons, a bootloop header, WipperSnapper's own boot banner.
_RESET_AFTER_CHECKIN_MARKERS = re.compile(
    r"ESP-ROM:|rst:0x[0-9a-fA-F]|invalid header|\[ws:boot\] build=|ESP Reset Reason:|"
    r"task_wdt: Task watchdog got triggered|Guru Meditation Error|Rebooting\.\.\."
)


async def _check_no_reset_after_checkin(ctx: BenchContext) -> None:
    """Fail the job when the DUT rebooted by itself after it checked in.

    A firmware-bench run used to end ``pass`` with the DUT task-watchdog
    rebooting mid-job (matrix D6 job 1be482a5). After a passing
    ``verify_checkin`` the serial capture from that point is scanned for
    reboot markers when the run ends. A stage that resets the DUT on purpose
    (power_cycle, flash, rescue stages, ``inject_pixelwrite``, ``diagnose``,
    a stage with ``expect_reset: true``) disarms it until the next
    check-in. Job ``params.assert_no_reset_after_checkin: false`` turns it off.
    """
    offset = ctx.checkin_serial_offset
    if offset is None or not ctx.assert_no_reset_after_checkin or not ctx.serial_log_path:
        return
    await asyncio.sleep(0.5)  # let the capture write its last lines
    text = _read_serial_since(ctx.serial_log_path, offset)
    m = _RESET_AFTER_CHECKIN_MARKERS.search(text or "")
    if not m:
        ctx.log_line("RESET_AFTER_CHECKIN_VERDICT ok=true (no reboot marker on serial)")
        return
    line = next((ln for ln in text.splitlines() if m.group(0) in ln), m.group(0)).strip()
    ctx.log_line(f"RESET_AFTER_CHECKIN_VERDICT ok=false marker={m.group(0)!r}")
    raise StageError(
        f"the DUT rebooted after it checked in (serial: {line[:200]!r}). A mid-job reboot "
        "is a failure, not a pass; set params.assert_no_reset_after_checkin: false, or "
        "expect_reset: true on the stage that causes it, if it is intended"
    )


def _refuse_protected_usb_paths(stages: list[dict[str, Any]], ctx: BenchContext) -> None:
    from hil_controller.usb_protection import (
        device_protected_hit,
        protected_hit,
        refusal,
        stage_protected_hit,
    )

    protected = list(ctx.protected_usb_paths)
    if not protected:
        return
    hit = device_protected_hit(ctx.device, protected)
    for port in (ctx.flash_serial_port, ctx.log_serial_port):
        hit = hit or (
            f"port {port} (protected {p})" if (p := protected_hit(port, protected)) else None
        )
    if hit:
        raise StageError(refusal("job", hit) + " (infra error, not a test verdict)")
    for i, stage in enumerate(stages, start=1):
        hit = stage_protected_hit(stage, protected)
        if hit:
            what = f"stage {i} ({stage.get('type')})"
            raise StageError(refusal(what, hit) + " (infra error, not a test verdict)")
