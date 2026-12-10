"""FirmwareBenchAdapter — interactive flash + protomq hold session.

Composes the building blocks into one time-boxed, extendable hold on a DUT:

* **flash phase** (``flash()``): stage the uploaded ``.bin`` onto the DUT host,
  launch a per-session protomq broker on the controller (discovering the ports
  it bound), then run the composable :mod:`bench_stages` pipeline
  (touch → erase → flash → verify → write secrets.json to MSC → power-cycle).
* **hold phase** (``run()``): keep protomq + serial capture (on the *post-reboot*
  log port) alive, streaming both to job log events, until the lease's
  ``expires_at`` passes or the job is cancelled. The window is extended by the
  ``/extend`` endpoint bumping the lease — the loop just re-reads it.
* **teardown** (``release()``): stop serial capture and kill protomq.

Host split: flash/serial/MSC act on the DUT host (``dut_transport``); protomq
runs on the controller (``controller_transport``, the LAN address the
freshly-flashed firmware reaches the broker at).

Live streaming: stage/serial/protomq callbacks are synchronous, so they push
onto an :class:`asyncio.Queue` drained in order by a background task that calls
the worker's async ``emit`` — preserving log ordering without lost lines.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from hil_controller.adapters.bench_stages import (
    BenchContext,
    DutLostError,
    HostUsbWedgedError,
    StageError,
    WrongBoardError,
    default_stages_for,
    run_stages,
    validate_stages,
    walk_stages,
)
from hil_controller.adapters.board_identity import resolve_identity_mode
from hil_controller.adapters.esp_image import chip_flash_bytes_from_names, parse_size
from hil_controller.adapters.esp_native_usb import (
    check_no_reset_after_erase,
    fold_s2_erase_into_flash,
    has_effective_power_control,
    native_usb_family,
    prefer_esptool_over_uf2,
    s2_secrets_first,
)
from hil_controller.adapters.flashers.base import Artifact
from hil_controller.adapters.flashers.bossac import SAMD51_APP_OFFSET
from hil_controller.adapters.littlefs_secrets import apply_secrets_storage
from hil_controller.adapters.power_verify import (
    PowerOffIneffectiveError,
    await_absent,
    resolve_require_power_drop,
    restore_after_ineffective,
)
from hil_controller.adapters.protomq_launcher import ProtomqLauncher
from hil_controller.adapters.serial_capture import SerialCaptureAdapter

log = logging.getLogger(__name__)

#: Window for the DUT to leave the bus after the teardown (on-demand) OFF.
_TEARDOWN_DISAPPEAR_S = 10.0

EmitFn = Callable[[str, dict[str, Any]], Awaitable[None]]


def _parse_offset(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, int):
        return value
    return int(str(value), 0)  # accepts "0x10000" or "65536"


def _msc_filter_from_serial(serial_port: str) -> str:
    """Derive the MSC by-path filter from a device's by-path serial node.

    The DUT's CDC serial and its USB-MSC volume share the same physical hub
    port, so the by-path fragment that selects the serial node also selects the
    MSC volume under ``/dev/disk/by-path`` (e.g. serial
    ``/dev/serial/by-path/platform-…usb-0:1.2:1.0`` → MSC ``…usb-0:1.2:1.2-scsi-…``
    → shared filter ``usb-0:1.2:``). This lets the controller fill the
    bench-specific MSC filter itself (like it does protomq host:port) so callers
    (CI / the skill) stay device-agnostic. Returns "" if no by-path is present.
    """
    if not serial_port:
        return ""
    m = re.search(r"usb-\d+:[0-9.]+:", serial_port)
    return m.group(0) if m else ""


#: Substrings that mark a stage failure as a **network-unreachable DUT host**
#: (vs a flash/logic error) — the host is off the network (often mid-reboot), so
#: the outage is transient and self-recovering. Matched case-insensitively against
#: the exception text. Deliberately connection-level only (no bare "timeout",
#: which a slow flash can also raise).
_HOST_UNREACHABLE_MARKERS = (
    "no route to host",
    "errno 113",
    "host is unreachable",
    "network is unreachable",
    "errno 101",
    "connection refused",
    "errno 111",
    "connection reset",
    "connection closed",
    "connection lost",
    "ssh connection",
    "could not connect",
)


def _writes_secrets(stage: dict[str, Any]) -> bool:
    """A stage that writes the job's secrets.json (MSC drive or LittleFS image)."""
    return stage.get("type") in ("write_secrets_msc", "write_secrets_littlefs") or bool(
        stage.get("type") == "flash" and stage.get("littlefs_secrets")
    )


def _is_host_unreachable_error(exc: BaseException) -> bool:
    """True when *exc* looks like the DUT host went network-unreachable mid-stage."""
    text = str(exc).lower()
    return any(marker in text for marker in _HOST_UNREACHABLE_MARKERS)



def soften_power_cycle_after_boot(
    stages: list[dict[str, Any]], device: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    """A device learned power-ineffective: don't fail the reboot the flash already did.

    The default native-USB lists end ``flash``/``verify --after watchdog_reset``
    then ``power_cycle``. The esptool reset has already booted the app; on a
    board whose OFF is learned to do nothing
    (:func:`~hil_controller.power_learning.learned_ineffective`) that trailing
    ``power_cycle`` can only fail as ``power_control_ineffective``. Each
    ``power_cycle`` right after an esptool write / verify whose ``--after`` boots
    the app gets ``require_power_drop: false`` (a missed drop is logged, the
    cycle goes on), unless the stage sets ``require_power_drop`` itself. The
    device record is not changed. Returns ``(stages, notes)``.
    """
    from hil_controller.adapters.bench_stages import _BOOTING_AFTER
    from hil_controller.power_learning import learned_ineffective

    if not learned_ineffective(device):
        return stages, []
    out = [dict(s) for s in stages]
    notes: list[str] = []
    for i in range(1, len(out)):
        st, prev = out[i], out[i - 1]
        if st.get("type") != "power_cycle" or st.get("require_power_drop") is not None:
            continue
        ptype = prev.get("type")
        esptool = str(prev.get("flasher") or "esptool") == "esptool"
        writes = (ptype in ("flash", "verify") and esptool) or (
            ptype == "esptool_rescue" and prev.get("action") == "write"
        )
        after = prev.get("after")
        after = None if after is None else str(after).strip().lower().replace("-", "_")
        if writes and after in _BOOTING_AFTER:
            st["require_power_drop"] = False
            notes.append(
                f"stage {i + 1} (power_cycle) after a booting {ptype}: "
                f"{device.get('id') or 'the DUT'}'s power switch is learned ineffective, so "
                "a missed drop there is only logged (the esptool reset already booted the app)"
            )
    return out, notes

class FirmwareBenchAdapter:
    def __init__(
        self,
        *,
        controller_transport: Any,
        dut_transport: Any,
        hub_transport: Any,
        job_id: str,
        device: dict[str, Any],
        params: dict[str, Any],
        payload: dict[str, Any] | None = None,
        secrets: dict[str, str] | None = None,
        controller_ip: str = "",
        protomq_repo: str = "",
        protomq_ref: str = "",
        jobs_dir: str = "/tmp/hil-jobs",
        auto_strand_id: str | None = None,
        usbip_server_addr: str = "",
    ) -> None:
        self.controller_transport = controller_transport
        self.dut_transport = dut_transport
        self.hub_transport = hub_transport
        self.job_id = job_id
        self.device = device
        self.params = params or {}
        self.payload = payload or {}
        self.secrets = secrets or {}
        self.controller_ip = controller_ip
        self.protomq_repo = protomq_repo
        self.protomq_ref = protomq_ref
        self.jobs_dir = jobs_dir
        # Strand this job requires + this device is routed to (from target.requires
        # matching). When set, _build_stages auto-prepends a select_i2c_strand.
        self._auto_strand_id = auto_strand_id
        # esp-usbip-bridge DUT: the bridge has no shell, so dut_transport is the
        # controller and the DUT's busid is attached here over usbip for the whole
        # session (re-attached across re-enumeration by an UsbipAttachKeeper).
        # hub_transport is the bridge (port power + presence). "" = not a bridge DUT.
        self.usbip_server_addr = usbip_server_addr
        self._usbip_keeper: Any | None = None
        self._usbip_tty: str = ""
        # The DUT host's hub-feed solenoid channels (never switched) and the nodes
        # of its always-on peer devices (wedge evidence). Loaded from the DB at the
        # start of the run; empty when there is no DB (unit tests, headless).
        self._hub_feeds: frozenset[int] = frozenset()
        #: The DUT host's solenoid press timings (None = defaults).
        self._solenoid_timing: Any = None
        self._peer_nodes: list[tuple[str, str | None]] = []
        self._protected_usb_paths: list[str] = []
        # power_control: um-hub: the DUT's hub port state observed at job start
        # (True on / False off / None unknown); teardown restores exactly that.
        self._um_hub_start_state: bool | None = None

        fw = self.params.get("firmware") or self.payload.get("firmware") or {}
        self._fw: dict = dict(fw)
        self._s2_secrets_first = False
        self._fw_local_path: str = fw.get("path", "")
        self._fw_offset: int = _parse_offset(fw.get("offset"), 0)

        self.window_minutes: int = int(self.params.get("window_minutes", 30) or 30)
        self._poll_s: float = float(self.params.get("hold_poll_s", 5.0) or 5.0)

        # runtime context injected by the worker via bind_runtime()
        self._emit: EmitFn | None = None
        self._db_path: str | None = None
        #: The teardown OFF runs once per job (release() and cleanup() both tear down).
        self._teardown_power_done = False

        # live-log plumbing + owned resources
        self._log_q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=8192)
        self._drain_task: asyncio.Task[None] | None = None
        self._protomq: ProtomqLauncher | None = None
        self._serial: SerialCaptureAdapter | None = None
        self._observer: Any | None = None
        self._observe_task: asyncio.Task[None] | None = None

        # Local (controller-side) log files captured during the hold; registered
        # as downloadable 'log' assets at teardown.
        self._serial_log_path: Path | None = None
        self._protomq_log_path: Path | None = None
        self._flash_log_path: Path | None = None
        self._probe_log_path: Path | None = None
        self._proto_echo_path: Path | None = None
        self._identity_path: Path | None = None
        self._littlefs_secrets_path: Path | None = None

        # surfaced to the worker's post-run log scrape (kept empty: we stream live)
        self._deploy_stdout = ""
        self._deploy_stderr = ""
        self._run_stdout = ""
        self._run_stderr = ""

    # ------------------------------------------------------------------ #
    # runtime binding (worker injects job-event sink + DB access)         #
    # ------------------------------------------------------------------ #

    def bind_runtime(self, *, emit: EmitFn, db_path: str | None, job_id: str) -> None:
        self._emit = emit
        self._db_path = db_path
        self.job_id = job_id

    def _sink(self, stream: str, msg: str) -> None:
        """Synchronous log sink for stage/serial/protomq callbacks."""
        try:
            self._log_q.put_nowait(("log", {"stream": stream, "msg": msg}))
        except asyncio.QueueFull:
            try:  # drop oldest to keep the newest line
                self._log_q.get_nowait()
                self._log_q.put_nowait(("log", {"stream": stream, "msg": msg}))
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass

    async def _drain_logs(self) -> None:
        while True:
            kind, payload = await self._log_q.get()
            if self._emit is not None:
                try:
                    await self._emit(kind, payload)
                except Exception:  # noqa: BLE001
                    log.warning("firmware-bench emit failed", exc_info=True)

    async def _flush_logs(self) -> None:
        """Emit any queued lines synchronously (used on teardown)."""
        while not self._log_q.empty() and self._emit is not None:
            kind, payload = self._log_q.get_nowait()
            try:
                await self._emit(kind, payload)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ #
    # DeviceAdapter protocol                                              #
    # ------------------------------------------------------------------ #

    async def acquire(self) -> None:
        return None

    async def reset(self) -> None:
        return None

    async def open_serial(self):  # noqa: ANN201
        return iter([])

    async def flash(self, artifact: dict | None = None) -> None:
        """Setup phase, guarded for host-reachability.

        Wraps the whole setup (firmware staging, serial resolution, pipeline) so a
        failure *anywhere* in it caused by the DUT host going network-unreachable
        (``No route to host`` / SSH drop — often mid auto-reboot) flags the host's
        devices temporary + ``retry_after``. The "No route" frequently strikes
        during ``_stage_firmware`` (a ``copy_to`` before any stage runs), which is
        why this guards the whole method, not just ``run_stages``. A
        ``HostUsbWedgedError`` is already flagged deeper in, so just re-raise it.
        """
        try:
            await self._run_flash(artifact)
        except HostUsbWedgedError:
            raise
        except Exception as exc:  # noqa: BLE001 — flag in passing, then re-raise
            if _is_host_unreachable_error(exc):
                await self._flag_host_unreachable(str(exc))
            raise

    async def _run_flash(self, artifact: dict | None = None) -> None:
        """Setup phase: stage firmware, run the pipeline (protomq + serial start
        as pipeline stages, at the right moment), persist the transcript."""
        self._drain_task = asyncio.create_task(
            self._drain_logs(), name=f"fwbench-logs-{self.job_id}"
        )

        # On-demand power: energise ONLY this DUT's channel and wait for it to
        # enumerate. Idle DUTs (incl. a flaky/bad board) stay off the bus, so a
        # single misbehaving device can't storm dwc_otg and wedge the whole hub.
        await self._load_host_power_context()
        await self._power_on_dut()
        # No explicit stages: the device's own flash cycle (esptool / UF2-MSC /
        # bossac / picotool), not the ESP32 one for everything (issue #19).
        requested = self.params.get("stages") or default_stages_for(self.device)
        # A job made only of bridge_rescue stages drives the DUT through the
        # bridge's own API. The bridge refuses rescue while the device is
        # imported over USB/IP, so such a job must not attach it, and there is no
        # local tty or staged image either (the stage uploads the image itself).
        bridge_only = self._bridge_only(requested)
        if self.usbip_server_addr and not bridge_only:
            await self._attach_usbip()
        elif bridge_only:
            self._sink("bench", "bridge_rescue job: driving the DUT through its bridge "
                       "(no usbip attach, no local serial)")

        work_root = PurePosixPath(f"/tmp/hil/{self.job_id}")
        # Explicit no-flash pipelines can deploy CircuitPython files or re-drive
        # installed firmware without staging an unrelated firmware artifact.
        needs_artifact = any(
            (
                s.get("type") in {"flash", "verify"}
                or (s.get("type") == "picotool_rescue" and s.get("action") == "load")
                or (s.get("type") == "esptool_rescue" and s.get("action") == "write")
                or (s.get("type") == "bossac_rescue" and s.get("action") == "write")
            )
            and not s.get("path")
            for s in requested
        )
        remote_bin = await self._stage_firmware(work_root) if needs_artifact else None

        # Controller-side log files for this session (registered as assets on
        # teardown). The serial capture writes here live; protomq stdout is
        # appended as it streams.
        local_log_dir = Path(self.jobs_dir) / self.job_id
        local_log_dir.mkdir(parents=True, exist_ok=True)
        self._serial_log_path = local_log_dir / "serial.log"
        self._protomq_log_path = local_log_dir / "protomq.log"
        self._flash_log_path = local_log_dir / "flash.log"
        self._probe_log_path = local_log_dir / "serial-probe.log"
        self._proto_echo_path = local_log_dir / "proto-echo.jsonl"
        self._identity_path = local_log_dir / "identity.json"
        self._littlefs_secrets_path = local_log_dir / "littlefs-secrets.json"

        if bridge_only:
            flash_port = log_port = ""
        else:
            flash_port = await self._resolve_serial(
                explicit=self.params.get("flash_serial_port"),
                filt=self.params.get("flash_port_filter"),
                fallback=self.device.get("serial_port") or self._usbip_tty or "",
            )
            log_port = await self._resolve_serial(
                explicit=self.params.get("log_serial_port"),
                filt=self.params.get("log_port_filter"),
                fallback=flash_port,
            )
        self._log_serial_port = log_port

        self._s2_secrets_first = await self._decide_s2_secrets_first(flash_port)
        stages = self._build_stages(log_port=log_port)
        validate_stages(stages)
        # Board identity check before the first esptool write: params.verify_identity
        # auto (default: enforce when the record has a MAC, else off) /
        # enforce / observe / off. Bad values fail here, before anything runs.
        verify_identity = self.params.get("verify_identity", "auto")
        try:
            identity_mode = resolve_identity_mode(verify_identity, self.device.get("mac"))
        except ValueError as exc:
            raise StageError(str(exc)) from exc
        self._sink(
            "bench", f"board identity check: {identity_mode} (verify_identity={verify_identity})"
        )
        family = native_usb_family(self.device, self.params.get("esptool_chip"))
        try:
            # ESP32-S2 first: a separate erase session would blank the chip and
            # lose download mode, so erase + flash (+ verify) become ONE
            # write_flash --erase-all session. Then refuse any reset after an erase.
            stages, fold_notes = fold_s2_erase_into_flash(stages, family)
            for note in fold_notes:
                self._sink("bench", note)
            check_no_reset_after_erase(list(walk_stages(stages)), family)
        except ValueError as exc:
            raise StageError(str(exc)) from exc
        if family:
            where = (
                f"over the USB/IP attachment from {self.usbip_server_addr} (the bridge has "
                "no shell; re-enumeration can drop it, prefer bridge_rescue)"
                if self.usbip_server_addr
                else "host-local on the DUT's own host (by-path, or the sysfs tty)"
            )
            self._sink("bench", f"native-USB {family}: esptool runs {where}")

        ctx = BenchContext(
            dut_transport=self.dut_transport,
            hub_transport=self.hub_transport,
            flash_serial_port=flash_port,
            log_serial_port=log_port,
            msc_filter=(
                self.params.get("msc_filter")
                or self.device.get("msc_filter")
                or _msc_filter_from_serial(self.device.get("serial_port", ""))
            ),
            device=self.device,
            db_path=self._db_path,
            artifact=(Artifact(path=str(remote_bin), kind="combined_bin", offset=self._fw_offset)
                      if remote_bin is not None else None),
            workspace_dir=self.params.get("workspace_dir", ""),
            pio_env=self.params.get("pio_env", ""),
            esptool_chip=self.params.get("esptool_chip", "auto"),
            # Spell reset modes / commands the way the host's esptool expects
            # (v5 hyphens, else underscores); "legacy" / "v5" pin it.
            esptool_cli=str(self.params.get("esptool_cli", "auto")),
            native_usb_family=family,
            esptool_baud=int(self.params.get("esptool_baud", 921600)),
            bossac_offset=_parse_offset(self.params.get("bossac_offset"), SAMD51_APP_OFFSET),
            sudo=bool(self.params.get("sudo", False)),
            emit=lambda m: self._sink("bench", m),
            secrets=self.secrets,
            # protomq launches mid-pipeline (after erase) via the launch_protomq
            # stage; serial capture starts before the reboot via start_serial_log.
            protomq_host="",
            protomq_port=0,
            launch_protomq=self._do_launch_protomq,
            encode_protobuf=self._encode_protobuf,
            encode_message=self._encode_message,
            decode_protobuf=self._decode_protobuf,
            protobuf_source=self._protobuf_source,
            start_serial=lambda: self._start_serial(log_port),
            pause_serial=self._pause_serial,
            resume_serial=self._resume_serial,
            serial_log_path=str(self._serial_log_path) if self._serial_log_path else "",
            probe_log_path=str(self._probe_log_path) if self._probe_log_path else "",
            proto_echo_path=str(self._proto_echo_path) if self._proto_echo_path else "",
            # Live-stream verbosity: "all" (default, everything) or "filtered"
            # (NOTABLE_LIVE_LINES allow-list). flash.log asset is always full.
            stream_log_level=str(self.params.get("log_level", "all")).lower(),
            local_firmware_path=self._fw_local_path,
            hub_feed_channels=self._hub_feeds,
            solenoid_timing=self._solenoid_timing,
            host_peer_nodes=list(self._peer_nodes),
            usb_on_dut_host=not self.usbip_server_addr,
            protected_usb_paths=list(self._protected_usb_paths),
            verify_identity=identity_mode,
            assert_no_reset_after_checkin=bool(
                self.params.get("assert_no_reset_after_checkin", True)
            ),
            chip_flash_bytes=self._chip_flash_bytes(),
            patch_flash_size=bool(self.params.get("patch_flash_size", False)),
            identity_path=str(self._identity_path) if self._identity_path else "",
            littlefs_secrets_path=(
                str(self._littlefs_secrets_path) if self._littlefs_secrets_path else ""
            ),
        )
        try:
            await run_stages(stages, ctx)
        except DutLostError as exc:
            # One board gone, host healthy (e.g. a native-USB S2 this job erased):
            # flag only this device, never the host, so no auto-reboot follows.
            await self._flag_device_lost(str(exc))
            raise
        except HostUsbWedgedError as exc:
            # The DUT never appeared even after full recovery → the host's USB
            # stack (dwc_otg) is wedged, not just this board. Flag the whole host
            # for reboot so /v1/targets reports it and new jobs are gated off it;
            # the reconciler reboots it (if HIL_AUTO_HOST_REBOOT) once jobs drain.
            await self._flag_host_wedged(str(exc))
            raise
        finally:
            # Always persist the command transcript, even if a stage failed —
            # the partial flash.log is exactly what's needed to diagnose.
            if self._flash_log_path is not None and ctx.transcript:
                try:
                    self._flash_log_path.write_text(ctx.transcript_text(), encoding="utf-8")
                except OSError:
                    pass

        # Fallback: if no start_serial_log stage ran (e.g. a flash-only cycle
        # with no power-cycle), attach serial capture now so the hold still logs.
        if self._serial is None and not bridge_only:
            await self._start_serial(log_port)

    @staticmethod
    def _bridge_only(stages: list[dict[str, Any]]) -> bool:
        """True when every stage is an on-bridge ``bridge_rescue`` stage."""
        flat = list(walk_stages(list(stages)))
        return bool(flat) and all(st.get("type") == "bridge_rescue" for st in flat)

    async def _flag_host_wedged(self, detail: str) -> None:
        """Flag the DUT's host reboot_required after a HostUsbWedgedError (best effort)."""
        host_id = self.device.get("hub_host_id") or self.device.get("host_id")
        if self._db_path is None or not host_id:
            return
        try:
            from hil_controller.config import get_settings
            from hil_controller.host_recovery import mark_host_wedged

            eta_s = get_settings().host_reboot_eta_s
            await mark_host_wedged(self._db_path, host_id, reboot_eta_s=eta_s)
            self._sink(
                "bench",
                f"HOST USB WEDGED: flagged {host_id} reboot_required "
                f"(retry_after ~{eta_s}s) — {detail}",
            )
        except Exception:  # noqa: BLE001 — flagging must never mask the original error
            log.warning("failed to flag host %s wedged", host_id, exc_info=True)

    async def _load_host_power_context(self) -> None:
        """Read the DUT host's hub-feed channels and always-on peer nodes (best effort)."""
        host_id = self.device.get("hub_host_id") or self.device.get("host_id")
        if self._db_path is None or not host_id:
            return
        try:
            from hil_controller.adapters.solenoid_hub import host_solenoid_timing
            from hil_controller.host_recovery import always_on_peers, host_power_layout
            from hil_controller.usb_protection import host_protected_usb_paths

            self._hub_feeds, _power_up = await host_power_layout(self._db_path, str(host_id))
            self._solenoid_timing = await host_solenoid_timing(self._db_path, str(host_id))
            self._protected_usb_paths = await host_protected_usb_paths(
                self._db_path, str(host_id)
            )
            if not self.usbip_server_addr:
                self._peer_nodes = await always_on_peers(
                    self._db_path, str(host_id), exclude_id=str(self.device.get("id") or ""),
                    hub_feeds=self._hub_feeds,
                )
        except Exception:  # noqa: BLE001 — context only; never fail the job on it
            log.warning("could not load host power layout for %s", host_id, exc_info=True)

    async def _flag_device_lost(self, detail: str) -> None:
        """Mark only this DUT unavailable after a DutLostError (best effort)."""
        dev_id = self.device.get("id")
        if self._db_path is None or not dev_id:
            return
        try:
            from hil_controller.host_recovery import mark_device_lost

            reason = await mark_device_lost(self._db_path, str(dev_id), detail)
            self._sink(
                "bench", f"DUT LOST: flagged {dev_id} unavailable (host not flagged) — {reason}"
            )
        except Exception:  # noqa: BLE001 — flagging must never mask the original error
            log.warning("failed to flag device %s lost", dev_id, exc_info=True)

    async def _flag_host_unreachable(self, detail: str) -> None:
        """Flag the DUT's host devices temporary after a network-unreachable stage error."""
        host_id = self.device.get("hub_host_id") or self.device.get("host_id")
        if self._db_path is None or not host_id:
            return
        try:
            from hil_controller.config import get_settings
            from hil_controller.host_recovery import mark_host_unreachable

            eta_s = get_settings().host_reboot_eta_s
            await mark_host_unreachable(self._db_path, host_id, reboot_eta_s=eta_s)
            self._sink(
                "bench",
                f"HOST UNREACHABLE: flagged {host_id} temporary (retry_after ~{eta_s}s) — {detail}",
            )
        except Exception:  # noqa: BLE001 — flagging must never mask the original error
            log.warning("failed to flag host %s unreachable", host_id, exc_info=True)

    def _solenoid_hub(self) -> Any:
        from hil_controller.adapters.solenoid_hub import SolenoidHubAdapter

        return SolenoidHubAdapter(
            transport=self.hub_transport,
            sudo=bool(self.params.get("sudo", False)),
            hub_feed_channels=self._hub_feeds,
            timing=self._solenoid_timing,
        )

    def _is_um_hub(self) -> bool:
        from hil_controller.adapters.um_smart_hub import uses_um_hub_power

        return uses_um_hub_power(self.device)

    def _bridge_power(self) -> Any:
        """BridgePortPower for a ``power_control: bridge-port`` DUT, else None."""
        from hil_controller.adapters.esp_usbip_bridge import BridgePortPower, bridge_power_force
        from hil_controller.hosts.esp_bridge import bridge_client_of

        force = bridge_power_force(self.device)
        client = bridge_client_of(self.hub_transport)
        port = self.device.get("hub_port_path")
        if force is None or client is None or not port:
            return None
        return BridgePortPower(client, str(port), force=force)

    def _um_hub_power(self) -> Any:
        """UmHubPortPower for a ``power_control: um-hub`` DUT, else None (raises on bad config)."""
        from hil_controller.adapters.um_smart_hub import db_audit, port_power_for_device

        return port_power_for_device(
            self.device,
            source=f"job:{self.job_id}",
            audit=db_audit(self._db_path or ""),
            on_line=lambda line: self._sink("bench", line),
        )

    async def _power_on_um_hub(self, hub: Any) -> None:
        """Job start on a Smart USB Hub port: switch it on only if it reads OFF.

        Unlike the solenoid's on-demand model these ports are normally left on
        (hub ``power_mode: boot``), so the job remembers what it found and
        teardown restores exactly that: a port found ON stays on, a port found
        OFF is switched off again. An unreadable hub switches nothing.
        """
        state = await hub.is_on()
        self._um_hub_start_state = state
        if state is None:
            self._sink(
                "bench", f"WARNING: {hub.label} state unreadable; power not switched"
            )
            return
        if state:
            self._sink("bench", f"on-demand power: {hub.label} already on; left as found")
            return
        try:
            await hub.on()
        except Exception as exc:  # noqa: BLE001 — same policy as the solenoid path
            self._sink("bench", f"WARNING: {hub.label} power on failed: {exc}")
            return
        node = self.device.get("serial_port") or ""
        if not node:
            await asyncio.sleep(3)
            return
        for _ in range(30):
            try:
                res = await self.dut_transport.exec(["test", "-e", node])
                if getattr(res, "exit_status", 1) == 0:
                    self._sink("bench", f"on-demand power: DUT enumerated at {node}")
                    await asyncio.sleep(2)
                    return
            except Exception:  # noqa: BLE001 — keep polling
                pass
            await asyncio.sleep(1)
        self._sink("bench", f"WARNING: DUT did not enumerate at {node} ~30s after power-on")

    async def _restore_um_hub(self) -> None:
        """Teardown for a Smart USB Hub port: back to the state seen at job start.

        Found OFF and now on -> off (this job powered it). Found ON and now off
        (a mid-job cycle whose ON failed) -> on, so an always-on DUT is never
        left dark. Unknown at start or now -> nothing switched. Best effort,
        audited like every switch.
        """
        start, self._um_hub_start_state = self._um_hub_start_state, None
        if start is None:
            return
        try:
            hub = self._um_hub_power()
            if hub is None:
                return
            now = await hub.is_on()
            if now is None or now == start:
                return
            if start:
                await hub.on()
            else:
                await hub.off()
            self._sink(
                "bench", f"on-demand power: restored {hub.label} to {'on' if start else 'off'}"
            )
        except Exception as exc:  # noqa: BLE001 — teardown best-effort
            log.warning("um-hub power restore at teardown failed: %s", exc)

    async def _attach_usbip(self) -> None:
        """Attach the bridge DUT's busid to its USB/IP receiver and keep it attached.

        The bridge always exports (no bind), so this is ``modprobe vhci-hcd`` +
        ``usbip attach -r <bridge> -b <busid>`` on the receiver (the device's SSH
        host, else the controller), then the new
        ``/dev/tty*`` is remembered as the serial fallback. An
        :class:`UsbipAttachKeeper` re-attaches whenever the DUT re-enumerates
        (power-cycle, 1200-baud touch into the ROM) for the rest of the session.
        """
        from hil_controller.adapters.esp_usbip_bridge import describe_channel_exhaustion
        from hil_controller.adapters.usbip_bridge import (
            UsbipAttachKeeper,
            UsbipBridge,
            diff_serial_ports,
        )
        from hil_controller.hosts.esp_bridge import bridge_client_of
        from hil_controller.hosts.local import LocalTransport

        busid = self.device.get("hub_port_path")
        if not busid:
            raise RuntimeError(
                f"firmware-bench: bridge DUT {self.device.get('id')!r} has no hub_port_path "
                "(its usbip busid on the bridge)"
            )
        bridge = UsbipBridge(
            server_tp=self.hub_transport,
            client_tp=self.dut_transport,
            server_addr=self.usbip_server_addr,
            busid=str(busid),
        )
        client = bridge_client_of(self.hub_transport)
        present = (lambda: client.device_present(str(busid))) if client is not None else None

        async def bridge_claims() -> Any:
            """Claims snapshot, or None (old firmware / probe failure — best effort)."""
            if client is None:
                return None
            try:
                return await client.claims()
            except Exception:  # noqa: BLE001 — accounting must never fail the job itself
                return None

        claims_before = await bridge_claims()
        before = await bridge.list_serial_ports()
        await bridge.ensure_vhci()
        keeper = UsbipAttachKeeper(
            bridge, present=present, on_line=lambda m: self._sink("bench", m)
        )
        if not await keeper.ensure_attached():
            # Distinguish bridge host-channel exhaustion from a generic attach
            # failure: the former is actionable (free a session / power off a
            # port) and must not read as a flaky generic EIO. Either way this
            # job failed admission; sessions other DUTs already hold are kept.
            exhaustion = describe_channel_exhaustion(claims_before, await bridge_claims())
            raise RuntimeError(
                f"firmware-bench: usbip attach of {busid} from {self.usbip_server_addr} failed"
                + (f" — {exhaustion}" if exhaustion else "")
                + " (infra error, not a test verdict)"
            )
        self._usbip_keeper = keeper
        if bridge.settle_s:
            await asyncio.sleep(bridge.settle_s)
        self._usbip_tty = diff_serial_ports(before, await bridge.list_serial_ports()) or ""
        self._sink(
            "bench",
            f"usbip: {busid} from {self.usbip_server_addr} attached on "
            + ("the controller" if isinstance(self.dut_transport, LocalTransport) else "its host")
            + (f" → {self._usbip_tty}" if self._usbip_tty else " (no new tty appeared)"),
        )
        totals = ((await bridge_claims()) or {}).get("totals") or {}
        if totals:
            self._sink(
                "bench",
                f"bridge claims: ~{totals.get('estimated_channels_in_use')}"
                f"/{totals.get('channels_total')} host channels held "
                f"({totals.get('connected_devices')} devices, "
                f"{totals.get('claimed_endpoints')} claimed endpoints, "
                f"{totals.get('exhaustion_events')} exhaustion events)",
            )
        keeper.start()

    async def _detach_usbip(self) -> None:
        if self._usbip_keeper is None:
            return
        try:
            await asyncio.wait_for(self._usbip_keeper.stop(detach=True), timeout=15.0)
        except (TimeoutError, Exception):  # noqa: BLE001 — teardown best-effort
            log.warning("usbip keeper stop/detach timed out during teardown")
        self._usbip_keeper = None

    def _own_channel(self) -> int | None:
        """This DUT's solenoid channel for job power, or None. A channel that
        feeds a whole hub (host ``hub_feed_channels``) is never switched by a
        job: the DUT is treated as always-powered."""
        channel = self.device.get("solenoid_channel")
        if channel is None:
            return None
        if int(channel) in self._hub_feeds:
            self._sink(
                "bench",
                f"on-demand power: solenoid ch {channel} feeds a whole hub on this host; "
                "not switched (DUT treated as always-powered)",
            )
            return None
        return int(channel)

    async def _power_on_dut(self) -> None:
        """On-demand power: energise this DUT's solenoid channel and wait for its
        by-path node to enumerate (handles the transient ``-32`` retry). No-op for a
        channel-less / pio DUT (assumed already powered). An esp-usbip-bridge DUT
        with ``power_control: bridge-port`` powers its bridge hub port instead and
        waits for the bridge to enumerate it (``GET /api/usb/devices/{busid}``).
        A ``power_control: um-hub`` DUT switches its Smart USB Hub port on only
        when it reads off (see :meth:`_power_on_um_hub`)."""
        try:
            hub = self._um_hub_power()
        except ValueError as exc:
            self._sink("bench", f"WARNING: um-hub power not used: {exc}")
            hub = None
        if hub is not None:
            await self._power_on_um_hub(hub)
            return
        bridge = self._bridge_power()
        if bridge is not None:
            self._sink("bench", f"on-demand power: switching on {bridge.label}")
            try:
                await bridge.on()
            except Exception as exc:  # noqa: BLE001 — same policy as the solenoid path
                self._sink("bench", f"WARNING: {bridge.label} power on failed: {exc}")
                return
            if await bridge.await_presence(True, timeout_s=30.0):
                self._sink(
                    "bench", f"on-demand power: DUT enumerated on the bridge at {bridge.port}"
                )
                await asyncio.sleep(2)  # settle before enter_bootloader
            else:
                self._sink(
                    "bench", f"WARNING: DUT did not enumerate at {bridge.port} ~30s after power-on"
                )
            return
        channel = self._own_channel()
        if channel is None or self.hub_transport is None:
            return
        node = self.device.get("serial_port") or ""
        self._sink("bench", f"on-demand power: energising solenoid ch {channel}")
        try:
            await self._solenoid_hub().port_on(int(channel))
        except Exception as exc:  # noqa: BLE001 — let the flow continue; enter_bootloader's
            self._sink(
                "bench", f"WARNING: port_on ch {channel} failed: {exc}"
            )  # recovery handles absence
            return
        if not node:
            await asyncio.sleep(3)
            return
        for _ in range(30):  # ~30s for the app CDC to enumerate
            try:
                res = await self.dut_transport.exec(["test", "-e", node])
                if getattr(res, "exit_status", 1) == 0:
                    self._sink("bench", f"on-demand power: DUT enumerated at {node}")
                    await asyncio.sleep(2)  # settle before enter_bootloader
                    return
            except Exception:  # noqa: BLE001 — keep polling
                pass
            await asyncio.sleep(1)
        self._sink("bench", f"WARNING: DUT did not enumerate at {node} ~30s after power-on")

    async def _power_off_dut(self) -> None:
        """On-demand power: de-energise this DUT's channel at teardown so it's idle-off.

        A Smart USB Hub port is restored to the state observed at job start
        (see :meth:`_restore_um_hub`). Runs once per job (``release`` and
        ``cleanup`` both tear down). The OFF's verified / ineffective outcome is
        learned into the device's ``power_control_effective``
        (:mod:`hil_controller.power_learning`).
        """
        if getattr(self, "_teardown_power_done", False):
            return
        self._teardown_power_done = True
        from hil_controller.power_learning import learn_power_control

        job = getattr(self, "job_id", "") or "?"
        async with learn_power_control(
            self._db_path, self.device.get("id"), source=f"job {job} teardown"
        ):
            await self._power_off_dut_once()

    def _skip_teardown_off(self) -> str | None:
        """Why the teardown OFF is skipped, else None.

        A device that was already learned ineffective when this job started
        (its last presence-checked OFF left it enumerated) is left on: pressing
        a switch known to do nothing proves nothing and would only re-report it.
        Not skipped when the job sends ``teardown_power_off: force`` or the
        learned state is older than
        :data:`~hil_controller.power_learning.RETEST_AFTER_S` (then the OFF
        re-tests the switch, so a repair is learned back).
        """
        from hil_controller.power_learning import (
            RETEST_AFTER_S,
            learned_age_s,
            learned_ineffective,
        )

        if not learned_ineffective(self.device):
            return None
        mode = str(self.params.get("teardown_power_off", "auto")).strip().lower()
        if mode in ("force", "true", "1", "yes", "on"):
            return None
        age = learned_age_s(self.device)
        if age is None or age >= RETEST_AFTER_S:
            return None
        return (
            f"{self._dut_id()}'s power switch is known ineffective (learned "
            f"{age / 3600:.1f} h ago: {self.device.get('power_control_reason') or 'no detail'}); "
            "teardown OFF skipped, DUT left on (send teardown_power_off: force to test it, "
            "or PATCH power_control_effective: null after fixing the switch)"
        )

    async def _power_off_dut_once(self) -> None:
        if self._is_um_hub():
            await self._restore_um_hub()
            return
        skip = self._skip_teardown_off()
        if skip is not None:
            self._sink("bench", f"on-demand power: {skip}")
            log.info("teardown: %s", skip)
            if self._emit is not None:
                try:
                    await self._emit(
                        "power_off_skipped",
                        {"phase": "teardown", "device": self._dut_id(), "message": skip},
                    )
                except Exception:  # noqa: BLE001
                    log.warning("firmware-bench emit failed", exc_info=True)
            return
        try:
            bridge = self._bridge_power()
        except Exception as exc:  # noqa: BLE001 — teardown best-effort
            log.warning("bridge power lookup at teardown failed: %s", exc)
            bridge = None
        required = resolve_require_power_drop(None, self.device)
        if bridge is not None:
            try:
                was_present = await bridge.present()  # False on a failed check: not verified
                await bridge.off()
                if was_present and not await await_absent(
                    bridge.present_checked,  # a bridge error is never "gone"
                    timeout_s=_TEARDOWN_DISAPPEAR_S,
                    poll_s=bridge.poll_s,
                ):
                    if required:
                        err = PowerOffIneffectiveError(
                            device=self._dut_id(),
                            backend=bridge.label,
                            timeout_s=_TEARDOWN_DISAPPEAR_S,
                        )
                        try:
                            await restore_after_ineffective(bridge.on, err)
                        except PowerOffIneffectiveError:
                            pass  # err now names the failed restore
                        await self._report_ineffective_off(err)
                        return
                    self._sink(
                        "bench",
                        f"on-demand power: {self._dut_id()} still enumerated after the "
                        f"OFF on {bridge.label} (require_power_drop=false: left off)",
                    )
                    return
                self._sink("bench", f"on-demand power: switched off {bridge.label}")
            except Exception as exc:  # noqa: BLE001 — teardown best-effort
                log.warning("%s power off at teardown failed: %s", bridge.label, exc)
            return
        channel = self._own_channel()
        if channel is None or self.hub_transport is None:
            return
        node = str(self.device.get("serial_port") or "")
        hub = self._solenoid_hub()
        notes: list[str] = []
        try:
            # Presence is sampled after the normalising presses; a check that
            # fails then means "cannot verify" (no warning, no re-power).
            verified = await hub.port_off_verified(
                int(channel),
                present=self._node_probe(node) if node else None,
                disappear_timeout_s=_TEARDOWN_DISAPPEAR_S,
                require_power_drop=required,
                device=self._dut_id(),
                on_line=notes.append,
            )
        except PowerOffIneffectiveError as err:
            await self._report_ineffective_off(err)
            return
        except Exception as exc:  # noqa: BLE001 — teardown best-effort
            log.warning("port_off ch %s at teardown failed: %s", channel, exc)
            return
        for note in notes:
            self._sink("bench", f"on-demand power: {note}")
        if verified is False:
            return  # not required: reported above, port left as the OFF left it
        done = "verified off" if verified else "OFF not verified"
        self._sink("bench", f"on-demand power: de-energised solenoid ch {channel} ({done})")

    def _dut_id(self) -> str:
        return str(self.device.get("id") or "the DUT")

    def _node_probe(self, node: str) -> Callable[[], Awaitable[bool]]:
        """``test -e`` on the DUT host; a failed check raises (unknown, never "gone")."""

        async def present() -> bool:
            res = await self.dut_transport.exec(["test", "-e", node])
            status = getattr(res, "exit_status", None)
            if status not in (0, 1):
                raise RuntimeError(f"test -e {node} exited {status}")
            return bool(status == 0)

        return present

    async def _report_ineffective_off(self, err: PowerOffIneffectiveError) -> None:
        """Teardown OFF left the DUT enumerated: a job event, a job-log line and,
        once, a temporary device flag; never "de-energised".

        Not a job failure (the verdict is already in); the port is back ON. The
        flag (``unavailable_reason`` starting ``power_control_ineffective``)
        keeps the next job off the device until the reconciler's presence probe
        clears it (``retry_after``), so a newly broken switch is seen. A device
        that was already learned ineffective when this job started
        (``power_control_effective`` false) is not flagged again: the fault is
        already on record (``/v1/targets``, the device page), and re-flagging
        would bench the board for ~15 minutes after every job. A device with
        ``require_power_drop: false`` never gets here.
        """
        from hil_controller.power_learning import learned_ineffective

        msg = str(err)
        self._sink("bench", f"on-demand power: INFRA WARNING at teardown: {msg}")
        log.warning("teardown: %s", msg)
        reason = ""
        dev_id = self.device.get("id")
        known = learned_ineffective(self.device)
        if known:
            self._sink(
                "bench",
                f"on-demand power: {dev_id} was already known power-ineffective; "
                "not flagged unavailable again",
            )
        elif self._db_path is not None and dev_id:
            try:
                from hil_controller.host_recovery import mark_device_power_ineffective

                reason = await mark_device_power_ineffective(self._db_path, str(dev_id), msg)
                self._sink("bench", f"on-demand power: flagged {dev_id} unavailable — {reason}")
            except Exception:  # noqa: BLE001 — flagging must never fail teardown
                log.warning("failed to flag device %s", dev_id, exc_info=True)
        if self._emit is not None:
            try:
                await self._emit(
                    err.code,
                    {
                        "phase": "teardown",
                        "device": err.device,
                        "backend": err.backend,
                        "message": msg,
                        "device_flagged": bool(reason),
                        "known_ineffective": known,
                    },
                )
            except Exception:  # noqa: BLE001
                log.warning("firmware-bench emit failed", exc_info=True)

    async def _signout_host_git(self) -> None:
        """Best-effort: clear per-job git/gh auth on the DUT host after a job so the
        next job's supplied PAT is used cleanly. Bounded + never raises; a no-op when
        gh isn't logged in / installed."""
        if self.dut_transport is None:
            return
        if self.usbip_server_addr:
            # Bridge DUT: dut_transport is the controller itself, whose own gh/git
            # credentials must not be logged out.
            return
        try:
            await asyncio.wait_for(
                self.dut_transport.exec(
                    [
                        "bash",
                        "-lc",
                        "gh auth logout 2>/dev/null; git credential-cache exit 2>/dev/null; true",
                    ]
                ),
                timeout=10,
            )
        except Exception:  # noqa: BLE001 — teardown hygiene must never fail the job
            pass

    def _build_stages(self, *, log_port: str) -> list[dict[str, Any]]:
        """Resolve the stage list and inject protomq-launch / serial-start.

        ``launch_protomq`` is inserted just before the first ``flash`` (so the
        broker only stands up once the chip is erased and about to be written —
        never orphaned by an erase failure). ``start_serial_log`` is inserted
        before the first ``power_cycle`` so the reboot's boot log is captured.
        Both are skipped if the operator already placed them explicitly.

        ``params.bare: true`` (rescue jobs) suppresses the ``launch_protomq``
        auto-insert entirely — a probe/BOOTSEL/reflash rescue should never drag
        the app broker in — while keeping the ``start_serial_log`` /
        ``print_boot_log`` inserts (and the strand auto-mux) intact.
        """
        stages = [
            dict(s) for s in (self.params.get("stages") or default_stages_for(self.device))
        ]
        family = native_usb_family(self.device, self.params.get("esptool_chip"))
        fw_name = str(
            self._fw.get("path") or self._fw.get("url") or self._fw.get("member") or ""
        )
        stages, uf2_notes = prefer_esptool_over_uf2(stages, family, fw_name)
        for note in uf2_notes:
            self._sink("bench", note)
        if getattr(self, "_s2_secrets_first", False):
            stages, first_notes = s2_secrets_first(stages)
            for note in first_notes:
                self._sink("bench", note)
        stages, soft_notes = soften_power_cycle_after_boot(stages, self.device)
        for note in soft_notes:
            self._sink("bench", note)

        # Auto-mux: the job required an I2C strand and this device is routed to
        # one — connect it up-front so the sensor chain is present before the DUT
        # boots its app (unless the operator already placed a select stage).
        if self._auto_strand_id and not any(
            s.get("type") == "select_i2c_strand" for s in stages
        ):
            stages.insert(0, {"type": "select_i2c_strand", "strand_id": self._auto_strand_id})

        # Boards whose WipperSnapper build has no USB drive (classic ESP32 /
        # Huzzah32 / Feather V2, C3 / C5 / C6 ...) read secrets.json from
        # LittleFS: params.secrets_storage auto (default) / msc / littlefs turns a
        # caller's write_secrets_msc into the LittleFS form, so existing callers
        # work unchanged. Before the protomq decision (the new form needs it too).
        try:
            stages, storage_notes = apply_secrets_storage(
                stages,
                self.device,
                mode=self.params.get("secrets_storage", "auto"),
                esptool_chip=self.params.get("esptool_chip"),
            )
        except ValueError as exc:
            raise StageError(str(exc)) from exc
        for note in storage_notes:
            self._sink("bench", note)

        # Only launch the local protomq for a write_secrets_msc that relies on it
        # (no explicit io_url). A write_secrets_msc pointing at an EXTERNAL broker
        # (e.g. io.adafruit.com for an AirLift board) doesn't need it — skipping
        # avoids a wasted ~60s clone/build + the strict-broker CONNECT-reject noise.
        bare = bool(self.params.get("bare", False))
        need_protomq = not bare and (
            any(
                _writes_secrets(s) and not s.get("io_url") for s in walk_stages(stages)
            )
            or bool(self.params.get("launch_protomq", False))
        )
        # The local protomq broker (aedes) is ANONYMOUS — any username/key
        # authenticates. So for a local-broker secrets write with no real creds
        # supplied, derive a stable per-job identity from the job id (16 lowercase
        # hex, no dashes) rather than relying on controller.env placeholders
        # ("hil"/"placeholder") that auth fine locally but are meaningless. A
        # CLOUD write_secrets (explicit io_url, e.g. io.adafruit.com) is left
        # untouched: it needs a real Adafruit IO account, validated at submit.
        if need_protomq:
            self._maybe_derive_anon_io_creds()
        if any(_writes_secrets(s) for s in walk_stages(stages)):
            self._apply_bench_wifi_fallback()
            # Fail before any hardware moves (d0aee9ea flashed first, then halted).
            from hil_controller.adapters.bench_stages import _require_wifi

            for s in walk_stages(stages):
                if _writes_secrets(s):
                    _require_wifi(s, BenchContext(None, None, "", secrets=self.secrets),
                                  str(s.get("type")))
        if need_protomq and not any(s.get("type") == "launch_protomq" for s in stages):
            idx = self._first_index(stages, "flash")
            if idx is None:
                idx = self._first_index(stages, "write_secrets_msc")
            if idx is None:
                idx = self._first_index(stages, "write_secrets_littlefs")
            stages.insert(idx if idx is not None else len(stages), {"type": "launch_protomq"})
        elif not need_protomq:
            self._sink(
                "bench",
                "bare mode (rescue): protomq will not be launched"
                if bare
                else "no secrets stage / launch_protomq → protomq will not be launched",
            )

        if log_port and not any(s.get("type") == "start_serial_log" for s in stages):
            pc = self._first_index(stages, "power_cycle")
            if pc is not None:
                stages.insert(pc, {"type": "start_serial_log"})

        # After the final reboot the app comes up and (eventually) exposes its
        # MSC volume — dump the boot log then, so a no-secrets reboot loop or a
        # crash is visible. Skipped if no power-cycle boots the app.
        if not any(s.get("type") == "print_boot_log" for s in stages):
            last_pc = self._last_index(stages, "power_cycle")
            if last_pc is not None:
                stages.insert(last_pc + 1, {"type": "print_boot_log"})
        return stages

    @staticmethod
    def anon_io_cred(job_id: str) -> str:
        """Anonymous-broker credential from a job id: 16 lowercase hex, no dashes.

        The local protomq broker doesn't validate credentials, so a per-job
        identity is all that's needed; using the job id keeps it stable and
        traceable. Falls back to ``"anon"`` for an empty/odd id.
        """
        token = (job_id or "").replace("-", "").lower()
        token = "".join(ch for ch in token if ch.isalnum())[:16]
        return token or "anon"

    def _maybe_derive_anon_io_creds(self) -> None:
        """Fill IO_USERNAME/IO_KEY from the job id for a local (anonymous) broker.

        Only when the supplied creds are empty or the known controller.env
        placeholders (``hil``/``placeholder``) — a real account (anything else)
        is preserved. Mutates ``self.secrets`` in place (shared with the
        :class:`BenchContext`, built after this).
        """
        key = (self.secrets.get("IO_KEY") or "").strip().lower()
        user = (self.secrets.get("IO_USERNAME") or "").strip().lower()
        if key not in ("", "placeholder") or user not in ("", "hil", "placeholder"):
            return  # a real account was supplied — leave it
        anon = self.anon_io_cred(self.job_id)
        self.secrets["IO_USERNAME"] = anon
        self.secrets["IO_KEY"] = anon
        self._sink("bench", f"local broker is anonymous → derived IO creds from job id ({anon})")

    def _s2_secrets_first_wanted(self, stages: list[dict[str, Any]]) -> bool:
        """Whether this job's S2 pipeline should write secrets before its flash.

        ``params.s2_secrets_first``: ``true`` / ``false``, or ``auto`` (default):
        a native-USB ESP32-S2 whose record names no power switch that works
        (:func:`has_effective_power_control`), with a ``write_secrets_msc``
        after an esptool ``flash``.
        """
        mode = str(self.params.get("s2_secrets_first", "auto")).strip().lower()
        if mode in ("false", "0", "no", "off"):
            return False
        if native_usb_family(self.device, self.params.get("esptool_chip")) != "esp32s2":
            return False
        flash_i = next(
            (i for i, s in enumerate(stages)
             if s.get("type") == "flash" and s.get("flasher", "esptool") == "esptool"),
            None,
        )
        if flash_i is None or not any(
            s.get("type") == "write_secrets_msc" for s in stages[flash_i + 1 :]
        ):
            return False
        return mode in ("true", "1", "yes", "on") or not has_effective_power_control(
            self.device
        )

    def _check_secrets_first_identity(self, boot_out: str) -> None:
        """Right board before its drive gets the job's secrets (no esptool session).

        Secrets-first writes ``secrets.json`` before any flash, so the board
        identity check (#56) would come too late: compare the MAC in this
        drive's ``wipper_boot_out.txt`` with the record now (verify_identity:
        enforce stops the job, observe logs, off skips).
        """
        from hil_controller.adapters.ws_checkin_identity import parse_boot_out, same_mac

        rec_mac = str(self.device.get("mac") or "").strip()
        try:
            mode = resolve_identity_mode(self.params.get("verify_identity"), rec_mac)
        except ValueError as exc:
            raise StageError(str(exc)) from exc
        _board, seen = parse_boot_out(boot_out)
        if mode == "off" or not rec_mac or not seen or same_mac(seen, rec_mac) is not False:
            return
        msg = (
            f"wrong board: wipper_boot_out.txt on {self._dut_id()}'s drive says MAC {seen}, "
            f"the record says {rec_mac}"
        )
        if mode == "enforce":
            raise WrongBoardError(
                f"{msg}. Nothing was written (secrets-first stopped before the secrets "
                "write); fix the cabling, the record or msc_filter (infra error, not a "
                "test verdict)"
            )
        self._sink("bench", f"WARNING: {msg} (verify_identity=observe: continuing)")

    def _chip_flash_bytes(self) -> int | None:
        """``params.chip_flash_size`` ("4MB"), else an ``N<MB>`` module code in the
        record's build target / model / id; None when unknown."""
        try:
            explicit = parse_size(self.params.get("chip_flash_size"))
        except ValueError as exc:
            raise StageError(f"params.chip_flash_size: {exc}") from exc
        return explicit or chip_flash_bytes_from_names(self.device)

    async def _decide_s2_secrets_first(self, flash_port: str) -> bool:
        """Secrets-first only when the board runs WipperSnapper now: its drive (and
        the secrets.json put on it) survives a flash with no erase. A
        CircuitPython / blank board keeps the normal order (logged)."""
        requested = self.params.get("stages") or default_stages_for(self.device)
        if not self._s2_secrets_first_wanted([dict(s) for s in requested]):
            return False
        from hil_controller.adapters.msc_secrets import read_msc_files

        msc_filter = (
            self.params.get("msc_filter")
            or self.device.get("msc_filter")
            or _msc_filter_from_serial(flash_port or self.device.get("serial_port", ""))
        )
        # WipperSnapper with no broker reboots about every 30 s and is off USB
        # for part of it (5a5a38ec): look for a while before calling it "not WS".
        attempts = int(self.params.get("s2_secrets_first_probe_attempts", 4))
        why = "no wipper_boot_out.txt on its drive"
        for attempt in range(max(1, attempts)):
            try:
                files = await read_msc_files(
                    self.dut_transport, msc_filter=msc_filter, globs=("wipper_boot_out.txt",)
                )
            except Exception as exc:  # noqa: BLE001 — not WS (or not on USB now)
                files = {}
                why = str(exc)
            else:
                why = "no wipper_boot_out.txt on its drive"
            if files:
                self._check_secrets_first_identity(next(iter(files.values())) or "")
                self._sink(
                    "bench",
                    "esp32s2 secrets-first: WipperSnapper is on the board now; writing "
                    "secrets.json to its drive before the flash",
                )
                return True
            if attempt < attempts - 1:
                await asyncio.sleep(8.0)
        self._sink(
            "bench",
            f"esp32s2 with no effective power control, but the running app is not "
            f"WipperSnapper ({why}): keeping the stage order (its secrets need a reboot "
            "after the flash)",
        )
        return False

    def _apply_bench_wifi_fallback(self) -> None:
        """A job with no Wi-Fi in its secrets gets the bench Wi-Fi (HIL_BENCH_WIFI_*).

        The web UI always filled it in; API callers that left it out wrote a
        ``secrets.json`` with no ``network_type_wifi`` and the board halted
        ("Could not find network_type_wifi", matrix 2026-12-09 job d0aee9ea).
        Mutates ``self.secrets`` in place (shared with the BenchContext). With
        no bench SSID configured either, the secrets stage itself fails with a
        clear error (bench_stages ``_require_wifi``).
        """
        if (self.secrets.get("WIFI_SSID") or "").strip():
            return
        from hil_controller.config import get_settings

        cfg = get_settings()
        if not cfg.bench_wifi_ssid:
            return
        self.secrets["WIFI_SSID"] = cfg.bench_wifi_ssid
        self.secrets["WIFI_PASSWORD"] = cfg.bench_wifi_password
        self._sink(
            "bench",
            "secrets: the job sent no WIFI_SSID; using the bench Wi-Fi (HIL_BENCH_WIFI_SSID)",
        )

    @staticmethod
    def _first_index(stages: list[dict[str, Any]], stype: str) -> int | None:
        # A stage counts if it, or a nested io_ws_expect ``step``, is ``stype``.
        return next(
            (i for i, s in enumerate(stages)
             if any(n.get("type") == stype for n in walk_stages([s]))),
            None,
        )

    @staticmethod
    def _last_index(stages: list[dict[str, Any]], stype: str) -> int | None:
        idxs = [
            i for i, s in enumerate(stages)
            if any(n.get("type") == stype for n in walk_stages([s]))
        ]
        return idxs[-1] if idxs else None

    async def _do_launch_protomq(self) -> tuple[str, int]:
        """Launch protomq and return ``(host, mqtt_port)`` for the secrets stage."""
        await self._launch_protomq()
        host = self.controller_ip or "127.0.0.1"
        port = self._protomq.mqtt_port if self._protomq else 0
        return host, int(port or 0)

    async def run(self) -> str:
        """Hold phase: keep protomq + serial alive until window end / cancel."""
        self._sink("bench", f"holding device for ~{self.window_minutes} min (extendable)")
        deadline_monotonic = time.monotonic() + self.window_minutes * 60
        while True:
            reason = await self._window_status(deadline_monotonic)
            if reason:
                self._sink("bench", f"ending hold: {reason}")
                break
            await asyncio.sleep(self._poll_s)
        return "pass"

    async def release(self) -> None:
        await self._teardown()

    async def cleanup(self) -> None:
        await self._teardown()

    # ------------------------------------------------------------------ #
    # helpers                                                             #
    # ------------------------------------------------------------------ #

    async def _stage_firmware(self, work_root: PurePosixPath) -> PurePosixPath:
        # Resolve the firmware to a controller-local path: an explicit
        # params.firmware.path, OR download params.firmware.url (public release
        # assets) or a GitHub Actions params.firmware.artifact, OR a prior
        # POST /v1/firmware upload (which set .path). The controller then copies
        # that file to the bench.
        if not self._fw_local_path and (self._fw.get("url") or self._fw.get("artifact")):
            import os as _os

            from hil_controller.adapters.firmware_fetch import (
                FirmwareFetchError,
                resolve_firmware_local,
            )

            dest_dir = str(Path(self.jobs_dir) / self.job_id / "firmware")
            tok = _os.environ.get("HIL_FIRMWARE_FETCH_TOKEN")
            self._sink(
                "bench",
                f"resolving firmware url={self._fw.get('url') or '(artifact)'} "
                f"member={self._fw.get('member') or '(default *combined.bin)'} "
                f"offset={self._fw.get('offset') or '0x0'} "
                f"sha256={self._fw.get('sha256') or '(none)'} "
                f"fetch_token={'present' if tok else 'absent'}",
            )
            try:
                self._fw_local_path = await resolve_firmware_local(
                    self._fw,
                    dest_dir=dest_dir,
                    token=tok,
                    on_line=lambda m: self._sink("bench", m),
                )
            except FirmwareFetchError as exc:
                raise RuntimeError(f"firmware-bench: {exc}") from exc
            self._sink("bench", f"fetched firmware from url → {self._fw_local_path}")
        if not self._fw_local_path:
            raise RuntimeError(
                "firmware-bench: no firmware (set params.firmware.path or .url, "
                "or upload via POST /v1/firmware)"
            )
        await self._link_firmware_asset(self._fw_local_path)
        remote_dir = work_root
        remote_bin = remote_dir / "firmware.bin"
        await self.dut_transport.exec(["mkdir", "-p", str(remote_dir)])
        await self.dut_transport.copy_to(Path(self._fw_local_path), remote_bin)
        self._sink("bench", f"staged firmware → {remote_bin} on DUT host")
        return remote_bin

    async def _encode_protobuf(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._protomq is None:
            raise RuntimeError("ProtoMQ must be launched before JSON injection")
        return await self._protomq.encode_payload(payload)

    async def _encode_message(self, message_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._protomq is None:
            raise RuntimeError("ProtoMQ must be launched before JSON injection")
        return await self._protomq.encode_message(message_type, payload)

    async def _decode_protobuf(self, frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self._protomq is None:
            raise RuntimeError("ProtoMQ must be launched before decoding")
        return await self._protomq.decode_frames(
            [{"topic": f["topic"], "hex": f["hex"]} for f in frames]
        )

    async def _protobuf_source(self) -> dict[str, str]:
        if self._protomq is None:
            raise RuntimeError("ProtoMQ must be launched before reading its protos")
        return await self._protomq.protobuf_source()

    async def _launch_protomq(self) -> None:
        from hil_controller.config import get_settings

        cfg = get_settings()
        repo = self.protomq_repo or cfg.protomq_repo
        # firmware-bench defaults to the displays-v2-testing broker branch, not
        # the arduino-ws default (main).
        ref = self.protomq_ref or cfg.firmware_bench_protomq_ref
        work_dir = str(Path(self.jobs_dir) / self.job_id / "protomq")
        self._protomq = ProtomqLauncher(
            controller_transport=self.controller_transport,
            repo=repo,
            ref=ref,
            work_dir=work_dir,
            active_script=self.params.get("protomq_script") or None,
            on_line=self._protomq_line,
            pat=self.params.get("protomq_pat") or self.params.get("pat") or None,
            credential_helper=cfg.git_credential_helper or None,
            proto_repo=self.params.get("protobuf_repo") or cfg.protobuf_repo,
            proto_ref=self.params.get("protobuf_ref") or cfg.protobuf_ref,
        )
        self._sink("bench", f"cloning + building protomq ({ref})")
        await self._protomq.clone_and_build()
        await self._protomq.start()
        self._sink(
            "bench",
            f"protomq up: mqtt={self._protomq.mqtt_port} api={self._protomq.api_port} "
            f"(DUT will use {self.controller_ip}:{self._protomq.mqtt_port})",
        )
        await self._start_observer()

    def _protomq_line(self, line: str) -> None:
        """protomq stdout sink: tee to the protomq.log file + job events."""
        if self._protomq_log_path is not None:
            try:
                # UTC ms timestamp so protomq.log lines up with serial/flash logs.
                ts = datetime.now(UTC).isoformat(timespec="milliseconds")
                with self._protomq_log_path.open("a", encoding="utf-8") as f:
                    f.write(f"{ts}  {line}\n")
            except OSError:
                pass
        self._sink("protomq", line)

    async def _start_observer(self) -> None:
        """MQTT log forwarding + optional script activation, on localhost."""
        if self._protomq is None or self._emit is None:
            return
        try:
            from hil_controller.adapters.protomq_observer import ProtoMQObserver
        except ImportError:
            return
        obs = ProtoMQObserver(
            broker_host="127.0.0.1",
            mqtt_port=self._protomq.mqtt_port or 1884,
            api_url=f"http://127.0.0.1:{self._protomq.api_port or 5173}",
        )
        script = self.params.get("protomq_script")
        if script:
            try:
                await obs.activate_script(script)
                self._sink("protomq", f"activated script {script!r}")
            except Exception as exc:  # noqa: BLE001
                self._sink("protomq", f"activate failed: {exc}")
        self._observer = obs
        self._observe_task = asyncio.create_task(
            obs.observe(self._emit), name=f"fwbench-mqtt-{self.job_id}"
        )

    async def _resolve_serial(
        self, *, explicit: str | None, filt: str | None, fallback: str
    ) -> str:
        """Resolve a serial path: explicit > by-id filter match > fallback."""
        if explicit:
            return explicit
        if filt:
            res = await self.dut_transport.exec(["ls", "-1", "/dev/serial/by-id/"])
            names = [
                ln.strip() for ln in (getattr(res, "stdout", "") or "").splitlines() if ln.strip()
            ]
            needle = filt.lower()
            match = next((n for n in names if needle in n.lower()), None)
            if match:
                return f"/dev/serial/by-id/{match}"
            self._sink("bench", f"WARNING: no /dev/serial/by-id matched {filt!r}; falling back")
        return fallback

    async def _start_serial(self, port: str) -> None:
        if self._serial is not None:
            return  # already capturing (start_serial_log stage ran)
        if not port:
            self._sink("bench", "no log serial port resolved; serial capture disabled")
            return
        baud = int(self.params.get("serial_baud", 115200))
        self._serial = SerialCaptureAdapter(
            transport=self.dut_transport,
            serial_path=port,
            baud=baud,
            on_line=lambda line: self._sink("serial", line),
            artifact_path=self._serial_log_path,
        )
        await self._serial.start()
        self._sink("bench", f"serial capture started on {port} @ {baud}")

    async def _pause_serial(self) -> None:
        """Release the serial port so an esptool op can use it (no-solenoid reset).
        No-op if no capture is running."""
        if self._serial is not None:
            await self._serial.pause()
            self._sink("bench", "serial capture paused (port released for esptool reset)")

    async def _resume_serial(self) -> None:
        """Re-attach serial capture after an esptool op (catches the boot/checkin log)."""
        if self._serial is not None:
            await self._serial.resume()
            self._sink("bench", "serial capture resumed")

    async def _window_status(self, deadline_monotonic: float) -> str | None:
        """Return a reason to end the hold, or None to keep holding."""
        # Cancellation / terminal state via the DB.
        if self._db_path:
            try:
                from hil_controller.db.connection import get_db, get_job
                from hil_controller.queue.leases import get_active_for_job

                async with get_db(self._db_path) as db:
                    row = await get_job(db, self.job_id)
                if row and row["state"] in ("cancelled", "error", "timeout", "finished"):
                    return f"job state {row['state']}"

                lease = await get_active_for_job(self._db_path, self.job_id)
                if lease is None:
                    return "lease released"
                if lease.get("expires_at"):
                    from datetime import datetime, timezone

                    now = datetime.now(UTC)
                    try:
                        if datetime.fromisoformat(lease["expires_at"]) <= now:
                            return "window expired"
                    except ValueError:
                        pass
                return None  # lease active, not expired
            except Exception as exc:  # noqa: BLE001
                log.warning("firmware-bench window poll failed: %s", exc)
        # Fallback when not DB-bound: monotonic deadline.
        if time.monotonic() >= deadline_monotonic:
            return "window expired (local timer)"
        return None

    async def _link_firmware_asset(self, local_path: str) -> None:
        """Tie the staged firmware to this job (Assets page + eventual purge).

        An uploaded image already has a ``kind='firmware'`` asset (job_id NULL) —
        link it to this job. A url-fetched / pre-staged path has none — register
        one. Best-effort; never breaks the flash.
        """
        if self._db_path is None or not local_path:
            return
        try:
            import os as _os

            from hil_controller.db.connection import get_db

            async with get_db(self._db_path) as db:
                cur = await db.execute(
                    "UPDATE assets SET job_id=? WHERE path=? AND kind='firmware' AND job_id IS NULL",  # noqa: E501
                    (self.job_id, local_path),
                )
                await db.commit()
                if (cur.rowcount or 0) > 0:
                    self._sink(
                        "bench",
                        f"linked uploaded firmware asset to job ({_os.path.basename(local_path)})",
                    )
                    return
                size = _os.path.getsize(local_path) if _os.path.isfile(local_path) else 0
                await db.execute(
                    "INSERT INTO assets (id, filename, path, size_bytes, kind, job_id, created_at) "
                    "VALUES (?, ?, ?, ?, 'firmware', ?, ?)",
                    (
                        str(uuid.uuid4()),
                        _os.path.basename(local_path),
                        local_path,
                        size,
                        self.job_id,
                        datetime.now(UTC).isoformat(),
                    ),
                )
                await db.commit()
                self._sink(
                    "bench", f"registered firmware asset for job ({_os.path.basename(local_path)})"
                )
        except Exception:  # noqa: BLE001 — asset bookkeeping must never break the flash
            log.warning("failed to link firmware asset for job %s", self.job_id, exc_info=True)

    async def _register_log_asset(self, path: Path | None, label: str) -> None:
        """Persist a captured log file as a downloadable 'log' asset.

        Mirrors the worker's deploy.log handling so serial / protomq output from
        a hold shows up on the Assets page and job detail, not only as events.
        """
        if self._db_path is None or path is None:
            return
        try:
            if not path.exists() or path.stat().st_size == 0:
                return
            from hil_controller.db.connection import get_db

            aid = str(uuid.uuid4())
            size = path.stat().st_size
            async with get_db(self._db_path) as db:
                await db.execute(
                    "INSERT INTO assets (id, filename, path, size_bytes, kind, job_id, created_at) "
                    "VALUES (?, ?, ?, ?, 'log', ?, ?)",
                    (aid, path.name, str(path), size, self.job_id, datetime.now(UTC).isoformat()),
                )
                await db.commit()
            self._sink("bench", f"saved {label} log ({size} bytes) as asset {path.name}")
        except Exception:  # noqa: BLE001 — asset capture must never fail teardown
            log.warning("failed to register %s log asset", label, exc_info=True)

    async def _teardown(self) -> None:
        if self._serial is not None:
            try:
                # Hard bound: never let serial teardown stall lease release / asset
                # registration, even if the SSH stream close hangs.
                await asyncio.wait_for(self._serial.stop(), timeout=8.0)
            except (TimeoutError, Exception):  # noqa: BLE001
                log.warning("serial stop timed out during teardown")
            self._serial = None
        if self._observe_task is not None:
            self._observe_task.cancel()
            try:
                await asyncio.wait_for(self._observe_task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._observe_task = None
        if self._observer is not None:
            try:
                await asyncio.wait_for(self._observer.deactivate(), timeout=5.0)
            except (TimeoutError, Exception):  # noqa: BLE001
                pass
            self._observer = None
        # A bridge DUT is attached to the controller: stop re-attaching and detach
        # before its port is switched off.
        await self._detach_usbip()
        # On-demand power: de-energise this DUT's channel so it's idle-off (only the
        # DUT under test is ever powered — a bad board can't storm the hub). BEFORE
        # protoMQ stops: WipperSnapper reboots (and leaves USB for a moment) when
        # its broker goes away, which a power-OFF check would take for the OFF
        # working (matrix 2026-12-09 infra 10: "verified off" on solenoids that
        # had not switched anything).
        await self._power_off_dut()
        if self._protomq is not None:
            try:
                await asyncio.wait_for(self._protomq.stop(), timeout=8.0)
            except (TimeoutError, Exception):  # noqa: BLE001
                log.warning("protomq stop timed out during teardown")
            self._protomq = None
        # Persist captured logs as downloadable assets (after the writers stop).
        await self._register_log_asset(self._flash_log_path, "flash")
        await self._register_log_asset(self._serial_log_path, "serial")
        await self._register_log_asset(self._protomq_log_path, "protomq")
        await self._register_log_asset(self._probe_log_path, "serial-probe")
        await self._register_log_asset(self._proto_echo_path, "proto-echo")
        await self._register_log_asset(self._identity_path, "identity")
        await self._register_log_asset(self._littlefs_secrets_path, "littlefs-secrets")
        await self._flush_logs()
        if self._drain_task is not None:
            self._drain_task.cancel()
            try:
                await self._drain_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._drain_task = None
        await self._flush_logs()  # the drain task is gone: emit anything left
        # Sign out any per-job git/gh auth on the DUT host so the next job's supplied
        # PAT is used cleanly (host-side per-session clones authenticate fresh — no
        # stale login leaks between jobs). Best-effort + bounded; a no-op when gh
        # isn't logged in (or isn't installed). Does NOT touch the controller's own
        # persistent gh credential helper (separate host).
        await self._signout_host_git()
