"""Phase-aware arduino-ws adapter: route each job phase to a chosen host.

WipperSnapper arduino-ws jobs used to run every phase on the DUT's host. That
host (rpi-displays) is too weak to compile WipperSnapper, so builds now route
to the controller. This adapter holds two transports — ``controller_transport``
(the controller, typically ``LocalTransport``) and ``dut_transport`` (the host
physically holding the DUT, over SSH) — and routes per an ``exec`` plan::

    exec = {
      "build_host":   "controller" | "dut-host",          # where `pio run` compiles
      "flash_mode":   "usbip" | "ship-artifacts",          # how firmware reaches the DUT
      "test_host":    "controller" | "dut-host" | "none",  # where the run command runs
      "protomq_host": "controller" | "dut-host" | "off",
      "pio_env":      "<platformio env>",
    }

Clone+build+secrets+run are delegated to an inner :class:`GitDeployAdapter`
bound to the run/build transport; this adapter adds the **flash** phase as a
distinct step (it is no longer fused into the build chain):

* ``usbip`` — bind the DUT's busid on its host, attach it onto the controller,
  upload from the controller against the freshly-enumerated serial port. Wrapped
  in an ``exclusive_device`` lease and torn down in a ``finally``.
* ``ship-artifacts`` — copy the built ``.pio/build/<env>/`` set to the DUT host
  and run esptool there.

**Native-USB ESP32-S2 boards flash host-local**, whatever the plan's default
``flash_mode``: their USB-OTG ROM loses download mode whenever a session ends,
so the USB/IP bind/attach (``pio upload``) cannot work. The build set is copied
to the DUT host, a 1200-baud touch puts the running app into the ROM (USB mode
read from sysfs, see :mod:`hil_controller.adapters.esp_native_usb`), and ONE
esptool session writes every segment with ``--before no_reset --after
watchdog_reset``.

**ESP32-S3 boards keep the plan's mode** (``pio upload`` over USB/IP works for
them) unless ``exec.native_usb_host_local: true`` opts in: the fixed four-file
host-local layout is not bench-verified on an S3 yet.

Fallback to the plan's mode (USB/IP by default): ``exec.native_usb_usbip:
true``, a DUT host with no shell (an esp-usbip-bridge), or a device record with
no ``hub_port_path`` (no USB location to read the mode from or to touch).
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from hil_controller.adapters.board_identity import (
    MISMATCH,
    UNREADABLE,
    UNRECORDED,
    compare_identity,
    normalize_mac,
    resolve_identity_mode,
)
from hil_controller.adapters.device_identify import read_identity_text
from hil_controller.adapters.esp_native_usb import (
    ROM,
    USB_JTAG,
    NativeUsbEntryError,
    enter_rom_download,
    native_usb_family,
)
from hil_controller.adapters.flashers.base import FlasherError
from hil_controller.adapters.flashers.esptool import EsptoolFlasher, stty_1200_touch_argv
from hil_controller.adapters.git_deploy import GitDeployAdapter
from hil_controller.adapters.usbip_bridge import UsbipBridge

log = logging.getLogger(__name__)

# esptool flash layout for ESP32-S3 (offsets match the Arduino/PlatformIO build).
_ESP32S3_ARTIFACTS = [
    ("0x0", "bootloader.bin"),
    ("0x8000", "partitions.bin"),
    ("0xe000", "boot_app0.bin"),
    ("0x10000", "firmware.bin"),
]

#: Same layout per chip family: the ESP32-S2 second-stage bootloader sits at
#: 0x1000, the S3's at 0x0.
_ARTIFACTS_BY_FAMILY = {
    "esp32s3": _ESP32S3_ARTIFACTS,
    "esp32s2": [("0x1000", "bootloader.bin"), *_ESP32S3_ARTIFACTS[1:]],
}


class ArduinoWsExecAdapter:
    def __init__(
        self,
        *,
        controller_transport: Any,
        dut_transport: Any,
        job_id: str,
        source: dict[str, Any],
        params: dict[str, Any],
        exec_plan: dict[str, Any],
        device: dict[str, Any],
        server_addr: str,
        secrets: dict[str, str] | None = None,
        secrets_format: str = "dotenv",
        work_dir: PurePosixPath | None = None,
    ) -> None:
        self.controller_transport = controller_transport
        self.dut_transport = dut_transport
        self.job_id = job_id
        self.source = source
        self.params = params
        self.exec_plan = exec_plan
        self.device = device
        self.server_addr = server_addr
        self.work_dir = work_dir or PurePosixPath(f"/tmp/hil/{job_id}")
        self._pio_env = exec_plan.get("pio_env", "")
        self._settle_s = 2.0

        self._build_host = exec_plan.get("build_host", "controller")
        self._flash_mode = exec_plan.get("flash_mode", "usbip")
        self._run_host = self._resolve_run_host()

        # Inner adapter handles clone + setup (compile-only) + secrets + run on
        # the build/run transport. Build and run must share a host (see deploy()).
        self._inner = GitDeployAdapter(
            transport=self._transport_for(self._build_host),
            job_id=job_id,
            source=source,
            params=params,
            secrets=secrets,
            secrets_format=secrets_format,
            work_dir=self.work_dir,
        )

        self._deploy_stdout = ""
        self._deploy_stderr = ""
        self._run_stdout = ""
        self._run_stderr = ""

    # ------------------------------------------------------------------ #
    # plan helpers                                                        #
    # ------------------------------------------------------------------ #

    def _resolve_run_host(self) -> str:
        test_host = self.exec_plan.get("test_host", "none")
        if test_host and test_host != "none":
            return test_host
        protomq_host = self.exec_plan.get("protomq_host", "off")
        if protomq_host and protomq_host != "off":
            return protomq_host
        return self._build_host

    def _transport_for(self, host: str) -> Any:
        if host == "dut-host":
            return self.dut_transport
        return self.controller_transport

    # ------------------------------------------------------------------ #
    # DeviceAdapter protocol                                              #
    # ------------------------------------------------------------------ #

    async def acquire(self) -> None:
        pass

    async def reset(self) -> None:
        pass

    async def flash(self, artifact: dict) -> None:
        await self.deploy()

    async def open_serial(self):
        return iter([])

    async def release(self) -> None:
        pass

    async def cleanup(self) -> None:
        await self._inner.cleanup()

    # ------------------------------------------------------------------ #
    # phases                                                              #
    # ------------------------------------------------------------------ #

    async def deploy(self) -> None:
        if self._run_host != self._build_host:
            raise NotImplementedError(
                f"build_host={self._build_host!r} and run_host={self._run_host!r} "
                "differ; cross-host build+run is not supported yet (the cloned "
                "repo + protomq only exist on the build host). Run build and "
                "test/protomq on the same host."
            )

        await self._inner.deploy()
        self._deploy_stdout = self._inner._deploy_stdout
        self._deploy_stderr = self._inner._deploy_stderr

        await self._flash()

    async def run(self) -> str:
        result = await self._inner.run()
        self._run_stdout = self._inner._run_stdout
        self._run_stderr = self._inner._run_stderr
        return result

    # ------------------------------------------------------------------ #
    # flash                                                               #
    # ------------------------------------------------------------------ #

    def effective_flash_mode(self) -> str:
        """``host-local`` for a native-USB ESP32-S2 (an ESP32-S3 only with
        ``native_usb_host_local: true``), else the plan's ``flash_mode``.

        Falls back to the plan's mode when ``native_usb_usbip: true``, when the
        DUT host has no shell (esp-usbip-bridge), or when the record has no
        ``hub_port_path``; the reason is logged.
        """
        from hil_controller.hosts.esp_bridge import bridge_client_of

        family = native_usb_family(self.device, self.exec_plan.get("esptool_chip"))
        planned = str(self._flash_mode)
        if not family or self.exec_plan.get("native_usb_usbip"):
            return planned
        if family == "esp32s3" and not self.exec_plan.get("native_usb_host_local"):
            return planned
        why = ""
        if bridge_client_of(self.dut_transport) is not None:
            why = "the DUT host is an esp-usbip-bridge (no shell to run esptool on)"
        elif not self.device.get("hub_port_path"):
            why = "the device record has no hub_port_path (no USB location to touch/read)"
        if why:
            log.warning(
                "native-USB %s host-local flash not possible: %s; using flash_mode %s",
                family, why, planned,
            )
            return planned
        return "host-local"

    async def _flash(self) -> None:
        mode = self.effective_flash_mode()
        if mode == "host-local":
            await self._flash_native_usb_host_local()
        elif mode == "ship-artifacts":
            await self._flash_ship_artifacts()
        else:
            await self._flash_usbip()

    async def _ship_build_set(self, names: list[str]) -> PurePosixPath:
        """Copy the build files to ``/tmp/hil/<job>-fw`` on the DUT host."""
        build_dir = self.work_dir / ".pio" / "build" / self._pio_env
        remote_dir = PurePosixPath("/tmp/hil") / f"{self.job_id}-fw"
        await self.dut_transport.exec(["mkdir", "-p", str(remote_dir)])
        with tempfile.TemporaryDirectory() as td:
            for fname in names:
                local = Path(td) / fname
                await self.controller_transport.copy_from(build_dir / fname, local)
                await self.dut_transport.copy_to(local, remote_dir / fname)
        return remote_dir

    async def _flash_native_usb_host_local(self) -> None:
        """Flash a native-USB ESP32-S2/S3 with esptool on its own bench host."""
        family = str(native_usb_family(self.device, self.exec_plan.get("esptool_chip")))
        layout = _ARTIFACTS_BY_FAMILY[family]
        remote_dir = await self._ship_build_set([name for _, name in layout])
        port = self.device.get("serial_port") or ""
        busid = self.device.get("hub_port_path")
        notes: list[str] = []

        async def touch(p: str) -> None:
            await self.dut_transport.exec(stty_1200_touch_argv(p))

        try:
            mode, port = await enter_rom_download(
                self.dut_transport,
                port=port,
                busid=str(busid) if busid else None,
                touch=touch,
                on_line=notes.append,
            )
        except NativeUsbEntryError as exc:
            self._deploy_stdout += "\n" + "\n".join(notes) + "\n"
            raise RuntimeError(f"flash ({family}, host-local): {exc}") from exc
        flasher = EsptoolFlasher(
            transport=self.dut_transport, port=port, chip=family, cli="auto",
            probe_no_stub=family == "esp32s2",
        )
        if mode.kind == USB_JTAG and not await flasher.is_in_download_mode():
            # S3 Serial/JTAG: its reset reaches the ROM even with no app running.
            await flasher.force_download_via_reset(on_line=notes.append)
        elif mode.kind not in (ROM, USB_JTAG):
            notes.append(f"USB mode {mode.label()}: trying esptool's own entry")
        # A USB-OTG ROM (303a:0002, every S2) drops off USB when an esptool
        # session ends, so it gets no separate identity read (job 4d1ffabb): the
        # write session's own connect output is checked instead, after it.
        otg_rom = mode.kind == ROM or family == "esp32s2"
        if otg_rom:
            notes.append(
                "board identity: no separate esptool session on the USB-OTG ROM; "
                "checking the MAC the write session prints when it connects"
            )
        else:
            await self._check_board_identity(flasher, port, notes)
        result = await flasher.write_segments(
            [(int(off, 0), str(remote_dir / name)) for off, name in layout],
            before="no_reset",
            after="watchdog_reset",
        )
        if otg_rom:
            await self._check_board_identity(
                flasher, port, notes, session_text=f"{result.raw_stdout}\n{result.raw_stderr}"
            )
        self._deploy_stdout += (
            "\n" + "\n".join(notes)
            + f"\n$ esptool ({family}, host-local {port}) write_flash --before no_reset "
            f"--after watchdog_reset\n" + result.raw_stdout
        )
        self._deploy_stderr += result.raw_stderr

    async def _check_board_identity(
        self,
        flasher: EsptoolFlasher,
        port: str,
        notes: list[str],
        *,
        session_text: str | None = None,
    ) -> None:
        """Right board on this port? Read its MAC (ROM-only at 115200, chip stays in
        download mode) and compare with the record before anything is written.

        ``params.verify_identity`` as for firmware-bench: ``auto`` (enforce when
        the record has a MAC, else no read), ``enforce``, ``observe``, ``off``.
        Enforced: a mismatch, or no readable MAC when the record has one, is a
        RuntimeError and nothing is written. No MAC on record: noted, the flash
        goes on.

        ``session_text``: check this finished write session's connect output
        instead of reading (USB-OTG ROM); a failure then says the board was
        written.
        """
        raw_expected = self.device.get("mac")
        try:
            mode = resolve_identity_mode(
                (self.params or {}).get("verify_identity"), raw_expected
            )
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        if mode == "off":
            return
        enforce = mode == "enforce"

        def _fail(msg: str, exc: BaseException | None = None) -> None:
            self._deploy_stdout += "\n" + "\n".join(notes) + "\n"
            done = (
                "The write session already wrote it (esptool cannot stop between "
                "connecting and writing on a USB-OTG ROM)"
                if session_text is not None
                else "Nothing was written"
            )
            raise RuntimeError(f"{msg}. {done} (infra error, not a test verdict)") from exc

        try:
            expected = normalize_mac(raw_expected)
        except ValueError:
            msg = f"the recorded mac {raw_expected!r} is not a MAC address (fix the device record)"
            if enforce:
                _fail(msg)
            notes.append(f"WARNING: {msg}; observing without it")
            expected = None
        try:
            text = (
                session_text
                if session_text is not None
                else await read_identity_text(flasher, before="no_reset")
            )
        except FlasherError as exc:
            if enforce and expected:
                _fail(
                    f"could not read the board identity at {port} (record expects "
                    f"{expected}): {exc}",
                    exc,
                )
            notes.append(f"WARNING: board identity unreadable at {port} ({exc}); continuing")
            return
        check = compare_identity(
            port=port, text=text, expected_mac=expected, expected_chip=self.device.get("chip")
        )
        notes.append(
            f"BOARD_IDENTITY verdict={check.verdict} mac={check.observed_mac} "
            f"chip={check.observed_chip} port={port} mode={mode}"
        )
        if check.verdict == MISMATCH or (check.verdict == UNREADABLE and expected):
            if enforce:
                _fail(check.detail)
            notes.append(f"WARNING: {check.detail} (verify_identity=observe: continuing)")
            return
        if check.verdict == UNRECORDED:
            notes.append(
                f"{check.detail}: record it with PATCH /v1/devices/{self.device.get('id')} "
                f'{{"mac": "{check.observed_mac}"}}'
            )

    async def _flash_usbip(self) -> None:
        # The job's exclusive_device lease is held by the scheduler for the
        # whole job lifetime (queue/scheduler.py), covering deploy+flash+run.
        # This phase must NOT take a second lease — that conflicts with the
        # job's own lease and self-deadlocks the flash. The usbip bridge
        # context manager handles its own bind/attach/detach/unbind teardown.
        busid = self.device["hub_port_path"]
        bridge = UsbipBridge(
            server_tp=self.dut_transport,
            client_tp=self.controller_transport,
            server_addr=self.server_addr,
            busid=busid,
            settle_s=self._settle_s,
        )
        async with bridge.attached() as port:
            if not port:
                raise RuntimeError(
                    f"usbip: no serial port appeared on the controller after "
                    f"attaching busid {busid} from {self.server_addr}"
                )
            self._deploy_stdout += f"\n$ usbip-attached {busid} → {port}\n"
            upload = [
                "bash",
                "-c",
                f". .venv/bin/activate && pio run -e {self._pio_env} "
                f"--target upload --upload-port {port}",
            ]
            res = await self.controller_transport.exec(upload, cwd=str(self.work_dir))
            self._deploy_stdout += res.stdout
            self._deploy_stderr += res.stderr
            if res.exit_status != 0:
                raise RuntimeError(
                    f"flash (pio upload) failed (exit {res.exit_status}): {res.stderr}"
                )

    async def _flash_ship_artifacts(self) -> None:
        remote_dir = await self._ship_build_set([fname for _, fname in _ESP32S3_ARTIFACTS])

        port = self.device.get("serial_port") or "/dev/ttyACM0"
        write_args = " ".join(f"{off} {name}" for off, name in _ESP32S3_ARTIFACTS)
        cmd = [
            "bash",
            "-c",
            f"esptool.py --chip esp32s3 --port {port} write_flash {write_args}",
        ]
        res = await self.dut_transport.exec(cmd, cwd=str(remote_dir))
        self._deploy_stdout += res.stdout
        self._deploy_stderr += res.stderr
        if res.exit_status != 0:
            raise RuntimeError(
                f"flash (esptool ship-artifacts) failed (exit {res.exit_status}): {res.stderr}"
            )
