"""Tests for the composable firmware-bench stage pipeline.

Each stage dispatches to a real adapter (EsptoolFlasher / PioUploadFlasher /
SolenoidHubAdapter) driven against an AsyncMock transport; assertions are on
the exact argv that reaches the wire and on pipeline ordering/validation.
"""

from __future__ import annotations

import asyncio
import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from hil_controller.adapters.bench_stages import (
    DEFAULT_FLASH_STAGES,
    BenchContext,
    HostUsbWedgedError,
    StageError,
    _await_serial_reboot,
    _detect_reboot,
    _recover_download_via_hub,
    run_stages,
    validate_stages,
)
from hil_controller.adapters.flashers.base import Artifact, FlasherError
from hil_controller.hosts.base import ExecResult


def _result(exit_status: int = 0, stdout: str = "", stderr: str = "") -> MagicMock:
    r = MagicMock(spec=ExecResult)
    r.exit_status = exit_status
    r.stdout = stdout
    r.stderr = stderr
    return r


def _transport() -> AsyncMock:
    t = AsyncMock()
    t.exec = AsyncMock(
        return_value=_result(0, stdout="Wrote 1000 bytes at 0x00000000 in 1.0 seconds")
    )
    return t


def _argvs(t: AsyncMock) -> list[list[str]]:
    return [c.args[0] for c in t.exec.call_args_list]


#: The MAC every ``_ctx`` device has on record, and what the fake esptool reads.
TEST_MAC = "f4:12:fa:5a:35:b4"
READ_MAC_OUT = f"Chip is ESP32-S3 (QFN56) (revision v0.2)\nMAC: {TEST_MAC}\n"


def _is_read_mac(argv: list[str]) -> bool:
    return "read_mac" in argv or "read-mac" in argv


class _IdentityAnswering:
    """The DUT transport as the stages see it: esptool ``read_mac`` (the board
    identity check) is answered with :data:`READ_MAC_OUT` and kept in
    ``identity_reads``; every other command goes to the test's own transport,
    looked up at call time (tests re-point ``tp.exec`` after building the ctx).
    So the production default (``verify_identity: auto`` with a recorded MAC =
    enforce) runs in every test, and pinned ``_argvs(tp)`` lists stay exact.
    """

    def __init__(self, inner: AsyncMock) -> None:
        self._inner = inner
        self.identity_reads: list[list[str]] = []

    async def exec(self, argv: list[str], **kw):
        if _is_read_mac(argv):
            self.identity_reads.append(list(argv))
            return _result(0, stdout=READ_MAC_OUT)
        return await self._inner.exec(argv, **kw)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


def _is_long_press(argv: list[str], ch: int | str) -> bool:
    """The solenoid OFF: one CLI ``port_on <ch> --on-duration <hold>`` press."""
    return argv[2:4] == ["port_on", str(ch)] and "--on-duration" in argv


class _SolenoidPower:
    """Shared power state: a long press drops the DUT, a short press brings it
    back; ``test -e`` on the DUT reports it. ``effective=False`` = presses do
    nothing (the solenoid no longer actuates)."""

    def __init__(self, *, effective: bool = True, powered: bool = True) -> None:
        self.effective = effective
        self.powered = powered

    def press(self, argv: list[str]) -> None:
        if self.effective and len(argv) > 2 and argv[2] == "port_on":
            self.powered = "--on-duration" not in argv


def _ctx(transport: AsyncMock, hub: AsyncMock | None = None, **kw) -> BenchContext:
    # Production default: the device has a MAC on record, so the identity check
    # is enforced before the first esptool write (fake esptool answers it).
    kw.setdefault("verify_identity", "auto")
    device = dict(kw.pop("device", None) or {})
    device.setdefault("mac", TEST_MAC)
    return BenchContext(
        dut_transport=_IdentityAnswering(transport),
        hub_transport=hub or transport,
        flash_serial_port="/dev/serial/by-id/usb-Adafruit_QT_Py-if00",
        artifact=Artifact(path="/tmp/combined.bin", kind="combined_bin", offset=0),
        esptool_chip="esp32s3",
        device=device,
        **kw,
    )


def _identity_reads(ctx: BenchContext) -> list[list[str]]:
    """The board-identity ``read_mac`` sessions a ``_ctx`` pipeline ran."""
    return ctx.dut_transport._inner.identity_reads  # _RecordingTransport -> proxy


# --------------------------------------------------------------------------- #
# validation                                                                  #
# --------------------------------------------------------------------------- #


def test_validate_stages_rejects_unknown_type() -> None:
    with pytest.raises(StageError, match="unknown bench stage type"):
        validate_stages([{"type": "flash"}, {"type": "frobnicate"}])


def test_validate_stages_accepts_default_cycle() -> None:
    validate_stages(DEFAULT_FLASH_STAGES)  # no raise


@pytest.mark.asyncio
async def test_run_stages_aborts_on_unknown_type() -> None:
    tp = _transport()
    with pytest.raises(StageError):
        await run_stages([{"type": "nope"}], _ctx(tp))
    assert tp.exec.await_count == 0  # fails before touching the wire


# --------------------------------------------------------------------------- #
# default cycle ordering: erase(no_reset) → flash(no_reset) → verify → power   #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_enter_bootloader_skips_reboot_when_already_in_download_mode() -> None:
    # flash_id probe returns chip info → already in download mode → no reboot/touch.
    tp = AsyncMock()
    tp.exec = AsyncMock(return_value=_result(0, stdout="Chip is ESP32-S3\nMAC: aa:bb:cc:dd:ee:ff"))
    ctx = _ctx(tp, device={"solenoid_channel": 4})
    await run_stages([{"type": "enter_bootloader"}], ctx)
    argvs = _argvs(tp)
    assert all(a[0] != "stty" for a in argvs)  # no 1200-touch needed
    assert all("port_off" not in a for a in argvs)  # no solenoid reboot


_BLANK_BOOT_LOG = (
    "ESP-ROM:esp32s3-20210327\n"
    "rst:0x7 (TG0WDT_SYS_RST),boot:0x8 (SPI_FAST_FLASH_BOOT)\n"
    "invalid header: 0xffffffff\n"
)


@pytest.mark.asyncio
async def test_enter_bootloader_rectifies_blank_flash_via_usbjtag_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Blank/boot-looping board: the 1200-touch never lands, so enter_bootloader
    # diagnoses (reads boot log → invalid header) and rectifies via the
    # USB-Serial/JTAG reset (--before default_reset) — no hub power-cycle needed.
    import hil_controller.adapters.flashers.esptool as esptool_mod

    async def _no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(esptool_mod.asyncio, "sleep", _no_sleep)

    async def _exec(argv, **kw):
        if argv and argv[0] == "stty":
            return _result(0)  # touch succeeds
        if argv and argv[0] == "bash":
            return _result(0, stdout=_BLANK_BOOT_LOG)  # read_boot_log
        if "flash_id" in argv:
            if "default_reset" in argv:  # force_download → syncs
                return _result(0, stdout="Chip is ESP32-S3\nMAC: f4:12:fa:5a:35:b4")
            return _result(1, stdout="Connecting....")  # no_reset probe → not in ROM
        return _result(0)

    tp = AsyncMock()
    tp.exec = AsyncMock(side_effect=_exec)
    ctx = _ctx(tp, device={"solenoid_channel": 4})
    await run_stages(
        [
            {
                "type": "enter_bootloader",
                "attempts": 2,
                "settle_s": 0,
                "diagnose_s": 1,
                "reset_attempts": 3,
            }
        ],
        ctx,
    )
    argvs = _argvs(tp)
    assert any(a and a[0] == "bash" for a in argvs)  # diagnosed (read boot log)
    assert any(
        "flash_id" in a and "default_reset" in a for a in argvs
    )  # rectified via USB-JTAG reset
    assert all("port_off" not in a for a in argvs)  # no hub power-cycle needed


@pytest.mark.asyncio
async def test_inject_pixelwrite_stage_records_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    import hil_controller.adapters.bench_stages as bs

    class _FakeInjector:
        def __init__(self, **kw) -> None:
            self.api_url = "http://127.0.0.1:5173"

        async def wait_for_checkin(self, timeout):
            return "io-wipper-qtpyX"

        async def fire_pixel_write(self, uid, pin="D0", color=200):
            return {
                "topic": f"hil/wprsnpr/{uid}/signals/broker/pixel",
                "payload_hex": "1a 09 08 01 12 02 44 30 18 c8 01",
                "echo_response": {"status": "OK"},
            }

        async def observe_reboot(self, uid, timeout):
            return True  # crash build → device re-checks-in

    monkeypatch.setattr(bs, "WsSignalInjector", _FakeInjector)
    tp = _transport()
    emitted: list[str] = []
    ctx = _ctx(
        tp,
        emit=emitted.append,
        protomq_host="127.0.0.1",
        protomq_port=1884,
        secrets={"IO_USERNAME": "hil"},
    )
    await run_stages([{"type": "inject_pixelwrite", "pin": "D0", "color": 200}], ctx)
    assert any("PIXELWRITE_VERDICT rebooted=true" in m for m in emitted)
    assert any("1a 09 08 01 12 02 44 30 18 c8 01" in m for m in emitted)  # exact payload logged
    assert getattr(ctx, "pixelwrite_rebooted") is True


@pytest.mark.asyncio
async def test_inject_pixelwrite_requires_protomq() -> None:
    tp = _transport()
    ctx = _ctx(tp)  # no protomq_host/port set
    with pytest.raises(StageError, match="needs protomq"):
        await run_stages([{"type": "inject_pixelwrite"}], ctx)


@pytest.mark.asyncio
async def test_inject_pixelwrite_fails_when_no_checkin(monkeypatch: pytest.MonkeyPatch) -> None:
    import hil_controller.adapters.bench_stages as bs

    class _FakeInjector:
        def __init__(self, **kw) -> None:
            self.api_url = "http://127.0.0.1:5173"

        async def wait_for_checkin(self, timeout):
            return None  # device never checked in

    monkeypatch.setattr(bs, "WsSignalInjector", _FakeInjector)
    ctx = _ctx(_transport(), protomq_host="127.0.0.1", protomq_port=1884)
    with pytest.raises(StageError, match="no DUT checkin"):
        await run_stages([{"type": "inject_pixelwrite", "checkin_timeout_s": 1}], ctx)


@pytest.mark.asyncio
async def test_verify_checkin_records_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    import hil_controller.adapters.bench_stages as bs

    class _FakeInjector:
        def __init__(self, **kw) -> None:
            pass

        async def wait_for_checkin(self, timeout):
            return "io-wipper-qtpyX"  # device checked in

    monkeypatch.setattr(bs, "WsSignalInjector", _FakeInjector)
    emitted: list[str] = []
    ctx = _ctx(
        _transport(),
        emit=emitted.append,
        protomq_host="127.0.0.1",
        protomq_port=1884,
        secrets={"IO_USERNAME": "hil"},
    )
    await run_stages([{"type": "verify_checkin"}], ctx)
    assert any("CHECKIN_VERDICT ok=true" in m for m in emitted)
    assert getattr(ctx, "checkin_ok") is True


@pytest.mark.asyncio
async def test_verify_checkin_fails_when_no_checkin(monkeypatch: pytest.MonkeyPatch) -> None:
    import hil_controller.adapters.bench_stages as bs

    class _FakeInjector:
        def __init__(self, **kw) -> None:
            pass

        async def wait_for_checkin(self, timeout):
            return None

    monkeypatch.setattr(bs, "WsSignalInjector", _FakeInjector)
    ctx = _ctx(_transport(), protomq_host="127.0.0.1", protomq_port=1884)
    with pytest.raises(StageError, match="no DUT checkin"):
        await run_stages([{"type": "verify_checkin", "checkin_timeout_s": 1}], ctx)


@pytest.mark.asyncio
async def test_verify_checkin_requires_protomq() -> None:
    ctx = _ctx(_transport())  # no protomq
    with pytest.raises(StageError, match="needs protomq"):
        await run_stages([{"type": "verify_checkin"}], ctx)


@pytest.mark.asyncio
async def test_diagnose_stage_reads_and_classifies() -> None:
    tp = AsyncMock()
    tp.exec = AsyncMock(return_value=_result(0, stdout=_BLANK_BOOT_LOG))
    emitted: list[str] = []
    ctx = _ctx(tp, emit=emitted.append)
    await run_stages([{"type": "diagnose", "diagnose_s": 1}], ctx)
    assert any(a and a[0] == "bash" for a in _argvs(tp))  # read serial
    assert any("blank_or_corrupt_flash" in m for m in emitted)  # classified + logged
    assert any("TG0WDT_SYS_RST" in m for m in emitted)  # reset reason surfaced


@pytest.mark.asyncio
async def test_flash_cycle_emits_expected_argv_in_order() -> None:
    tp = _transport()
    # The erase→flash→verify→power slice (enter_bootloader covered separately).
    # No solenoid channel → power_cycle falls back to esptool soft reset.
    cycle = [s for s in DEFAULT_FLASH_STAGES if s["type"] != "enter_bootloader"]
    await run_stages(cycle, _ctx(tp, device={"flasher": "esptool"}))
    argvs = _argvs(tp)
    assert len(argvs) == 4

    erase, flash, verify, reset = argvs
    assert erase[-3:] == ["--after", "no_reset", "erase_flash"]
    assert "--after" in flash and flash[-3:] == ["write_flash", "0x0", "/tmp/combined.bin"]
    assert verify[-3:] == ["verify_flash", "0x0", "/tmp/combined.bin"]
    # soft-reset fallback: flash_id with --after watchdog_reset (native-USB-safe;
    # only falls back to hard_reset if the watchdog reset itself fails)
    assert "--after" in reset and reset[reset.index("--after") + 1] == "watchdog_reset"
    assert reset[-1] == "flash_id"


@pytest.mark.asyncio
async def test_flash_cycle_identity_read_at_115200_rest_at_job_baud() -> None:
    """H1: the ROM-only identity read runs at 115200 (no CHANGE_BAUDRATE, so a
    UART-bridge ROM is still at 115200 for the next --before no_reset session);
    erase / flash / verify keep the job's 921600."""
    tp = _transport()
    cycle = [s for s in DEFAULT_FLASH_STAGES if s["type"] in ("erase", "flash", "verify")]
    ctx = _ctx(tp, device={"flasher": "esptool"}, esptool_baud=921600)
    await run_stages(cycle, ctx)
    reads = _identity_reads(ctx)
    assert len(reads) == 1
    read = reads[0]
    assert read[read.index("--baud") + 1] == "115200"
    assert "--no-stub" in read
    assert read[read.index("--before") + 1] == "no_reset"
    assert read[read.index("--after") + 1] == "no_reset"
    argvs = _argvs(tp)
    assert [a[-3] if a[-3] == "verify_flash" else a[-1] for a in argvs][:1] == ["erase_flash"]
    assert len(argvs) == 3
    for argv in argvs:
        assert argv[argv.index("--baud") + 1] == "921600"
        assert "--no-stub" not in argv
    # The read precedes the erase in the transcript.
    cmds = [e["cmd"] for e in ctx.transcript]
    assert cmds[0].endswith("read_mac") and cmds[1].endswith("erase_flash")


@pytest.mark.asyncio
async def test_identity_auto_is_off_without_a_recorded_mac() -> None:
    """H2: no MAC on record = no extra esptool session (auto resolves to off)."""
    tp = _transport()
    ctx = _ctx(tp, device={"mac": None})
    await run_stages([{"type": "flash", "offset": "0x0"}], ctx)
    assert _identity_reads(ctx) == []
    assert len(_argvs(tp)) == 1


@pytest.mark.asyncio
async def test_identity_off_skips_the_read_even_with_a_recorded_mac() -> None:
    tp = _transport()
    ctx = _ctx(tp, verify_identity="off")
    await run_stages([{"type": "erase"}, {"type": "flash", "offset": "0x0"}], ctx)
    assert _identity_reads(ctx) == []


@pytest.mark.asyncio
async def test_identity_rejects_unknown_mode() -> None:
    ctx = _ctx(_transport(), verify_identity="strict")
    with pytest.raises(StageError, match="verify_identity must be one of"):
        await run_stages([{"type": "flash", "offset": "0x0"}], ctx)


@pytest.mark.asyncio
async def test_flash_recovery_reads_identity_once() -> None:
    """A wedged write that goes through hub recovery and retries never re-reads."""
    calls = {"n": 0}

    async def dut_exec(argv, **kw):
        if "write_flash" in argv:
            calls["n"] += 1
            if calls["n"] == 1:
                return _result(2, stderr="Chip is ESP32-S3\nA fatal error occurred: Write timeout")
        return _result(0, stdout="Wrote 1000 bytes at 0x00000000 in 1.0 seconds")

    dut = _transport()
    dut.exec = AsyncMock(side_effect=dut_exec)
    ctx = _ctx(dut, hub=_transport(), device={"solenoid_channel": 4})

    async def _no_recover(stage, ctx, *, reason):
        return None

    import hil_controller.adapters.bench_stages as bs

    orig = bs._recover_download_via_hub
    bs._recover_download_via_hub = _no_recover  # type: ignore[assignment]
    try:
        await run_stages([{"type": "flash", "offset": "0x0", "min_retry_s": 0}], ctx)
    finally:
        bs._recover_download_via_hub = orig  # type: ignore[assignment]
    assert calls["n"] == 2
    assert len(_identity_reads(ctx)) == 1


@pytest.mark.asyncio
async def test_power_cycle_no_solenoid_pauses_serial_around_esptool_reset() -> None:
    """No-solenoid power_cycle must pause the serial capture around the esptool reset
    (they'd otherwise fight over the DUT's single CDC port), then resume to catch
    the boot/checkin log."""
    tp = _transport()
    calls: list[str] = []

    async def _pause() -> None:
        calls.append("pause")

    async def _resume() -> None:
        calls.append("resume")

    ctx = _ctx(tp, device={"flasher": "esptool"}, pause_serial=_pause, resume_serial=_resume)
    await run_stages([{"type": "power_cycle"}], ctx)
    assert calls == ["pause", "resume"]  # capture released then re-taken
    # the esptool reset (watchdog_reset flash_id) ran between them
    assert any("--after" in a and "watchdog_reset" in a and a[-1] == "flash_id" for a in _argvs(tp))


@pytest.mark.asyncio
async def test_power_cycle_reset_via_esptool_ignores_mapped_solenoid_channel() -> None:
    """reset_via=esptool forces the esptool watchdog-reset even when a
    solenoid_channel is mapped (kept for the usb-ip UI) — reliable for native-USB."""
    tp = _transport()
    ctx = _ctx(tp, device={"solenoid_channel": 3, "model": "QT Py ESP32-S3"})
    await run_stages([{"type": "power_cycle", "reset_via": "esptool"}], ctx)
    # esptool reset ran; the solenoid CLI was NOT invoked despite the mapped channel
    assert any("--after" in a and "watchdog_reset" in a and a[-1] == "flash_id" for a in _argvs(tp))
    assert not any("solenoid_hub_cli" in " ".join(a) for a in _argvs(tp))




@pytest.mark.asyncio
async def test_power_cycle_fails_fast_on_non_esp_board_without_power_control() -> None:
    """A DUT with no solenoid/bridge power and a non-Espressif chip must fail fast
    with remediation, not retry esptool into serial noise (issue #16)."""
    tp = _transport()
    ctx = _ctx(tp, device={"id": "mcu-pico-w", "model": "Raspberry Pi Pico W"})
    with pytest.raises(StageError, match="esptool only speaks to Espressif ROMs"):
        await run_stages([{"type": "power_cycle"}], ctx)
    assert not any("flash_id" in a for a in _argvs(tp))  # esptool never invoked


@pytest.mark.asyncio
async def test_power_cycle_reset_via_esptool_refused_on_non_esp_board() -> None:
    tp = _transport()
    ctx = _ctx(tp, device={"id": "mcu-pyportal", "model": "PyPortal M4 Titano",
                           "flasher": "uf2-msc", "solenoid_channel": 3})
    with pytest.raises(StageError, match="esptool only speaks to Espressif ROMs"):
        await run_stages([{"type": "power_cycle", "reset_via": "esptool"}], ctx)


@pytest.mark.asyncio
async def test_power_cycle_fallback_allowed_by_model_hint_without_flasher() -> None:
    """ESP devices without a flasher row (several rpi-displays boards) keep the
    esptool fallback via the model hint."""
    tp = _transport()
    ctx = _ctx(tp, device={"id": "mcu-feather-oled", "model": "Feather ESP32-S3"})
    await run_stages([{"type": "power_cycle"}], ctx)
    assert any("--after" in a and a[-1] == "flash_id" for a in _argvs(tp))


# --------------------------------------------------------------------------- #
# power_cycle with a real solenoid channel                                    #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_recover_via_hub_raises_host_wedged_when_node_absent() -> None:
    """Full recovery exhausted (touch + USB-JTAG reset + hub cycle), the serial
    node never appears AND the host shows it too (the DUT's parent hub is gone)
    → HostUsbWedgedError (not a generic StageError), so the controller can flag
    the host for reboot."""

    class _FakeFlasher:
        async def force_download_via_reset(self, **kw):
            return False

        async def enter_download_mode(self, **kw):
            raise FlasherError("device did not enter download mode")

    async def dut_exec(argv, **kw):
        if argv[:2] == ["test", "-e"]:
            return _result(1)  # by-path node ABSENT
        return _result(0)

    dut = _transport()
    dut.exec = AsyncMock(side_effect=dut_exec)
    ctx = _ctx(dut, hub=_transport(), device={"solenoid_channel": 4, "hub_port_path": "1-1.2"})
    ctx.make_flasher = lambda which: _FakeFlasher()  # type: ignore[method-assign]
    with pytest.raises(HostUsbWedgedError, match="parent hub 1-1 MISSING"):
        await _recover_download_via_hub(
            {"recover_node_wait_s": 0}, ctx, reason="touch + USB-JTAG reset failed"
        )


@pytest.mark.asyncio
async def test_recover_via_hub_reraises_generic_when_node_present() -> None:
    """If the node IS present but download entry still fails, it's a stuck board,
    not a wedged host — keep the generic FlasherError (no false host-reboot)."""

    class _FakeFlasher:
        async def force_download_via_reset(self, **kw):
            return False

        async def enter_download_mode(self, **kw):
            raise FlasherError("stuck")

    power = _SolenoidPower()

    async def dut_exec(argv, **kw):
        if argv[:2] == ["test", "-e"]:
            return _result(0 if power.powered else 1)  # node present once powered
        return _result(0)

    async def hub_exec(argv, **kw):
        power.press(argv)
        return _result(0)

    dut = _transport()
    dut.exec = AsyncMock(side_effect=dut_exec)
    hub = _transport()
    hub.exec = AsyncMock(side_effect=hub_exec)
    ctx = _ctx(dut, hub=hub, device={"solenoid_channel": 4})
    ctx.make_flasher = lambda which: _FakeFlasher()  # type: ignore[method-assign]
    with pytest.raises(FlasherError):
        await _recover_download_via_hub({}, ctx, reason="x")
    # and it must NOT be the wedged subtype
    try:
        await _recover_download_via_hub({}, ctx, reason="x")
    except HostUsbWedgedError:  # pragma: no cover
        pytest.fail("should not flag host wedged when the node is present")
    except FlasherError:
        pass


@pytest.mark.asyncio
async def test_power_cycle_uses_solenoid_when_channel_mapped() -> None:
    dut = _transport()
    hub = _transport()
    ctx = _ctx(dut, hub=hub, device={"solenoid_channel": 3})
    # await_enumeration:false → the timed power_cycle path (no presence probes).
    await run_stages(
        [{"type": "power_cycle", "off_s": 4.0, "settle_s": 0, "await_enumeration": False}], ctx
    )
    hub_argvs = _argvs(hub)
    # power_cycle == OFF (normalise ONs + one long press) then a short ON, channel 3;
    # off_s may lengthen the host hold (3.0 s default), never shorten it
    assert [a[2:] for a in hub_argvs] == [
        ["port_on", "3"],
        ["port_on", "3"],
        ["port_on", "3", "--on-duration", "4.0"],
        ["port_on", "3"],
    ]
    assert dut.exec.await_count == 0  # no esptool fallback when channel exists


@pytest.mark.asyncio
async def test_power_cycle_awaits_disappear_then_reappear() -> None:
    """Default path: confirm present → power off → await the by-path node vanish
    → power on → await it re-enumerate, all via `test -e` probes on the DUT."""
    hub = _transport()
    # test -e exit codes: present (pre-OFF sample) → absent, and staying absent
    # for the 4 s confirm window + the re-check before the ON → present (back)
    seq = iter([0] + [1] * 10 + [0])

    async def dut_exec(argv, **kw):
        if argv[:2] == ["test", "-e"]:
            return _result(next(seq, 0))
        return _result(0)

    dut = _transport()
    dut.exec = AsyncMock(side_effect=dut_exec)
    ctx = _ctx(dut, hub=hub, device={"solenoid_channel": 3})
    await run_stages([{"type": "power_cycle", "off_s": 0.5, "settle_s": 0}], ctx)
    hub_argvs = _argvs(hub)
    assert any(_is_long_press(a, 3) for a in hub_argvs)
    assert hub_argvs[-1][2:] == ["port_on", "3"]
    # presence was probed (pre-check + disappear + reappear)
    probes = [a for a in _argvs(dut) if a[:2] == ["test", "-e"]]
    assert len(probes) >= 3


# --------------------------------------------------------------------------- #
# per-stage path/offset overrides (multi-image flashing)                      #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_await_serial_reboot_detects_marker_past_offset(tmp_path) -> None:
    log = tmp_path / "serial.log"
    log.write_text("pre-inject boot: WipperSnapper found these WiFi networks:\n")
    offset = log.stat().st_size  # everything above is pre-inject — must be ignored
    # No reset banner yet → times out False.
    assert await _await_serial_reboot(str(log), offset, timeout_s=0.6) is False
    # Append a crash reset banner → detected.
    with open(log, "a") as fh:
        fh.write("ERROR: ...\nESP-ROM:esp32s3-20210327\n")
    assert await _await_serial_reboot(str(log), offset, timeout_s=2.0) is True


class _FakeInjector:
    def __init__(self, mqtt_rebooted: bool, delay: float = 0.0) -> None:
        self._r = mqtt_rebooted
        self._delay = delay

    async def observe_reboot(self, uid: str, *, timeout: float) -> bool:
        if not self._r:
            await asyncio.sleep(min(timeout, 5.0))  # silent until the window ends
            return False
        await asyncio.sleep(self._delay)
        return True


@pytest.mark.asyncio
async def test_detect_reboot_serial_beats_slow_mqtt(tmp_path) -> None:
    log = tmp_path / "serial.log"
    log.write_text("rst:0x1 (POWERON)\nESP-ROM:esp32s3\n")  # crash banner already present
    inj = _FakeInjector(mqtt_rebooted=False)  # MQTT would never re-checkin in time
    rebooted, how = await _detect_reboot(
        inj, "uid-1", serial_path=str(log), serial_offset=0, timeout_s=2.0
    )
    assert rebooted is True and how == "serial reset banner"


@pytest.mark.asyncio
async def test_detect_reboot_mqtt_when_no_serial(tmp_path) -> None:
    log = tmp_path / "serial.log"
    log.write_text("(graceful) ERROR: Pixel strand not found\n")  # no reset banner
    inj = _FakeInjector(mqtt_rebooted=True)
    rebooted, how = await _detect_reboot(
        inj, "uid-1", serial_path=str(log), serial_offset=0, timeout_s=2.0
    )
    assert rebooted is True and how == "MQTT re-checkin"


@pytest.mark.asyncio
async def test_detect_reboot_survived_when_neither(tmp_path) -> None:
    log = tmp_path / "serial.log"
    log.write_text("ERROR: Pixel strand not found, can not write a color!\n")
    inj = _FakeInjector(mqtt_rebooted=False)
    rebooted, how = await _detect_reboot(
        inj, "uid-1", serial_path=str(log), serial_offset=0, timeout_s=1.0
    )
    assert rebooted is False


@pytest.mark.asyncio
async def test_flash_stage_offset_override_accepts_hex_string() -> None:
    tp = _transport()
    await run_stages(
        [{"type": "flash", "path": "/tmp/app.bin", "offset": "0x10000"}],
        _ctx(tp),
    )
    argv = _argvs(tp)[0]
    assert argv[-3:] == ["write_flash", "0x10000", "/tmp/app.bin"]


@pytest.mark.asyncio
async def test_flash_stage_falls_back_to_context_artifact() -> None:
    tp = _transport()
    await run_stages([{"type": "flash"}], _ctx(tp))
    argv = _argvs(tp)[0]
    assert argv[-3:] == ["write_flash", "0x0", "/tmp/combined.bin"]


@pytest.mark.asyncio
async def test_flash_stage_without_image_raises() -> None:
    tp = _transport()
    ctx = BenchContext(
        dut_transport=tp,
        hub_transport=tp,
        flash_serial_port="/dev/ttyACM0",
        artifact=None,
    )
    with pytest.raises(StageError, match="no image"):
        await run_stages([{"type": "flash"}], ctx)


# --------------------------------------------------------------------------- #
# flasher selection                                                           #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_flash_stage_via_pio_uses_pio_run() -> None:
    tp = _transport()
    ctx = _ctx(tp, workspace_dir="/tmp/hil/ws", pio_env="adafruit_qtpy_esp32s3_n4r2")
    await run_stages([{"type": "flash", "flasher": "pio"}], ctx)
    argv = _argvs(tp)[0]
    assert argv[0] == "bash"
    assert "pio run -e adafruit_qtpy_esp32s3_n4r2 --target upload" in argv[2]


@pytest.mark.asyncio
async def test_unknown_flasher_raises() -> None:
    tp = _transport()
    with pytest.raises(StageError, match="unknown flasher"):
        await run_stages([{"type": "flash", "flasher": "no-such-flasher"}], _ctx(tp))


@pytest.mark.asyncio
async def test_flash_recovers_via_power_cycle_after_write_wedge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # First write_flash wedges (JTAG "Write timeout"); the stage power-cycles +
    # re-enters download mode and the retry succeeds.
    import hil_controller.adapters.flashers.esptool as esptool_mod

    async def _no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(esptool_mod.asyncio, "sleep", _no_sleep)
    writes = {"n": 0}

    power = _SolenoidPower()

    async def _exec(argv, **kw):
        power.press(argv)
        if argv[:2] == ["test", "-e"]:
            return _result(0 if power.powered else 1)
        if "write_flash" in argv:
            writes["n"] += 1
            if writes["n"] == 1:  # non-transient fail → no internal retry, stage recovers
                return _result(1, stdout="Stub flasher running\nA fatal error occurred: wedged")
            return _result(0, stdout="Wrote 16 bytes at 0x0")
        if "flash_id" in argv:  # is_in_download_mode probe → already there after power-cycle
            return _result(0, stdout="Chip is ESP32-S3\nMAC: aa:bb:cc:dd:ee:ff")
        return _result(0)

    tp = AsyncMock()
    tp.exec = AsyncMock(side_effect=_exec)
    lines: list[str] = []
    ctx = _ctx(tp, device={"solenoid_channel": 4}, emit=lines.append)
    # min_retry_s=0 → skip the quick-retry window so a wedge escalates straight
    # to the power-cycle recovery (kept fast + deterministic).
    await run_stages(
        [{"type": "flash", "before": "no_reset", "after": "no_reset", "min_retry_s": 0}], ctx
    )

    assert writes["n"] == 2  # failed once, succeeded on the retry
    argvs = _argvs(tp)
    assert any(_is_long_press(a, 4) for a in argvs)  # hub power-cycle happened (OFF press)
    assert any(a[2:] == ["port_on", "4"] for a in argvs)
    assert any("recovering" in ln for ln in lines)


@pytest.mark.asyncio
async def test_flash_no_recovery_without_solenoid_channel() -> None:
    # No channel → no power-cycle recovery; the flasher error propagates.
    async def _exec(argv, **kw):
        if "write_flash" in argv:
            return _result(1, stdout="Stub flasher running\nA fatal error occurred: wedged")
        return _result(0)

    tp = AsyncMock()
    tp.exec = AsyncMock(side_effect=_exec)
    with pytest.raises(Exception):  # FlasherToolFailed propagates
        await run_stages([{"type": "flash", "min_retry_s": 0}], _ctx(tp, device={}))


@pytest.mark.asyncio
async def test_erase_retries_within_window(monkeypatch: pytest.MonkeyPatch) -> None:
    # A transient glitch on the first erase is retried (within the ≥10s window)
    # and succeeds — no power-cycle, no failure.
    import hil_controller.adapters.bench_stages as bs

    async def _no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(bs.asyncio, "sleep", _no_sleep)
    calls = {"n": 0}

    async def _exec(argv, **kw):
        if "erase_flash" in argv:
            calls["n"] += 1
            if calls["n"] == 1:
                return _result(1, stdout="Stub flasher running\nA fatal error occurred: glitch")
            return _result(0)
        return _result(0)

    tp = AsyncMock()
    tp.exec = AsyncMock(side_effect=_exec)
    lines: list[str] = []
    ctx = _ctx(tp, device={}, emit=lines.append)
    await run_stages([{"type": "erase", "after": "no_reset"}], ctx)  # no raise
    assert calls["n"] == 2  # retried once, then succeeded
    assert any("erase attempt 1 failed" in ln for ln in lines)


# --------------------------------------------------------------------------- #
# bootloader touch                                                            #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_bootloader_touch_runs_stty_at_1200(monkeypatch: pytest.MonkeyPatch) -> None:
    import hil_controller.adapters.flashers.esptool as esptool_mod

    async def _no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(esptool_mod.asyncio, "sleep", _no_sleep)
    tp = _transport()
    await run_stages([{"type": "bootloader_touch", "settle_s": 0}], _ctx(tp))
    argv = _argvs(tp)[0]
    assert argv == ["stty", "-F", "/dev/serial/by-id/usb-Adafruit_QT_Py-if00", "1200"]


# --------------------------------------------------------------------------- #
# log sink                                                                     #
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# write_secrets_msc stage                                                     #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_write_secrets_msc_stage_uses_protomq_port_and_filter() -> None:
    async def _exec(argv, **kwargs):
        if argv[:2] == ["ls", "-1"]:
            return _result(0, stdout="usb-Adafruit_QT_Py_ESP32-S3-0:0")
        if argv[:3] == ["udisksctl", "mount", "-b"]:
            return _result(0, stdout="Mounted /dev/sda at /media/pi/WIPPER.")
        return _result(0)

    tp = AsyncMock()
    tp.exec = AsyncMock(side_effect=_exec)
    ctx = _ctx(
        tp,
        device={},
        msc_filter="QT_Py_ESP32-S3",
        protomq_host="192.168.1.169",
        protomq_port=1885,
        secrets={"IO_USERNAME": "bench", "IO_KEY": "k", "WIFI_SSID": "N", "WIFI_PASSWORD": "p"},
    )
    await run_stages([{"type": "write_secrets_msc"}], ctx)

    tee_call = next(c for c in tp.exec.call_args_list if c.args[0][0] == "tee")
    import json as _json

    body = _json.loads(tee_call.kwargs["stdin"].decode())
    assert body["io_url"] == "192.168.1.169"
    assert body["io_port"] == 1885
    assert body["network_type_wifi"]["network_ssid"] == "N"


@pytest.mark.asyncio
async def test_write_secrets_msc_stage_merges_secrets_extra_without_logging_it() -> None:
    async def _exec(argv, **kwargs):
        if argv[:2] == ["ls", "-1"]:
            return _result(0, stdout="usb-Adafruit_QT_Py_ESP32-S3-0:0")
        if argv[:3] == ["udisksctl", "mount", "-b"]:
            return _result(0, stdout="Mounted /dev/sda at /media/pi/WIPPER.")
        return _result(0)

    tp = AsyncMock()
    tp.exec = AsyncMock(side_effect=_exec)
    lines: list[str] = []
    ctx = _ctx(
        tp,
        device={},
        msc_filter="QT_Py_ESP32-S3",
        protomq_host="192.168.1.169",
        protomq_port=1884,
        secrets={"IO_USERNAME": "bench", "IO_KEY": "k", "WIFI_SSID": "N", "WIFI_PASSWORD": "p"},
        emit=lines.append,
    )
    extra = {"network_type_wifi": {"network_country": "XQ"}, "io_key": "override"}
    await run_stages([{"type": "write_secrets_msc", "secrets_extra": extra}], ctx)

    tee_call = next(c for c in tp.exec.call_args_list if c.args[0][0] == "tee")
    import json as _json

    body = _json.loads(tee_call.kwargs["stdin"].decode())
    assert body["network_type_wifi"]["network_country"] == "XQ"
    assert body["network_type_wifi"]["network_ssid"] == "N"
    assert body["io_key"] == "k"  # credentials from secrets win
    assert not any("XQ" in ln or "override" in ln for ln in lines)  # values never logged


@pytest.mark.asyncio
async def test_write_secrets_msc_stage_rejects_non_object_extra() -> None:
    ctx = _ctx(_transport(), msc_filter="X", protomq_host="h", protomq_port=1884)
    with pytest.raises(StageError, match="secrets_extra must be a JSON object"):
        await run_stages([{"type": "write_secrets_msc", "secrets_extra": ["x"]}], ctx)


@pytest.mark.asyncio
async def test_write_secrets_msc_stage_requires_broker() -> None:
    tp = _transport()
    ctx = _ctx(tp, msc_filter="X", protomq_port=0)  # no port → cannot point firmware anywhere
    with pytest.raises(StageError, match="broker host"):
        await run_stages([{"type": "write_secrets_msc"}], ctx)


@pytest.mark.asyncio
async def test_transcript_captures_commands_and_output() -> None:
    chip = (
        "esptool.py v4.7\nChip is ESP32-S3 (revision v0.2)\nMAC: 7c:df:a1:b2:c3:d4\n"
        "Wrote 1000 bytes at 0x00000000\nHash of data verified.\n"
    )
    tp = AsyncMock()
    tp.exec = AsyncMock(return_value=_result(0, stdout=chip))
    lines: list[str] = []
    ctx = _ctx(tp, device={}, emit=lines.append)
    await run_stages([{"type": "flash", "offset": "0x0"}], ctx)

    # The board-identity read (enforced: the record has a MAC) is in the
    # transcript too, ahead of the write.
    assert len(ctx.transcript) == 2
    assert ctx.transcript[0]["cmd"].endswith("read_mac")
    entry = ctx.transcript[1]
    assert "write_flash 0x0 /tmp/combined.bin" in entry["cmd"]
    assert entry["exit"] == 0
    assert "Chip is ESP32-S3" in entry["stdout"]
    # full transcript text (the downloadable flash.log) carries cmd + output
    txt = ctx.transcript_text()
    assert (
        "$ python3 -m esptool" in txt
        and "MAC: 7c:df:a1:b2:c3:d4" in txt
        and "Hash of data verified" in txt
    )
    # ALL output (not a whitelist) surfaced to the live log, with a UTC-ms stamp
    assert any("Chip is ESP32-S3" in ln for ln in lines)
    assert any("Hash of data verified" in ln for ln in lines)
    assert any(re.search(r"\d{4}-\d\d-\d\dT.*→ exit 0", ln) for ln in lines)


def test_record_masks_secret_values_last4() -> None:
    # `tee` echoes secrets.json to stdout; the credential value must be masked to
    # last-4 in BOTH the stored transcript (flash.log) and the live stream, while
    # the command, the field names, and the public username stay readable.
    tp = AsyncMock()
    lines: list[str] = []
    ctx = _ctx(
        tp,
        device={},
        emit=lines.append,
        secrets={
            "IO_USERNAME": "playground_example",
            "IO_KEY": "aio_realKEY9876",
            "WIFI_SSID": "bench-wifi",
            "WIFI_PASSWORD": "hunter2pass",
        },
    )
    body = (
        '{"io_username": "playground_example", "io_key": "aio_realKEY9876", '
        '"wifi_password": "hunter2pass"}'
    )
    ctx.record(["tee", "/media/pi/WIPPER/secrets.json"], _result(0, stdout=body))

    entry = ctx.transcript[0]
    blob = entry["stdout"] + "\n".join(lines)
    assert "aio_realKEY9876" not in blob and "hunter2pass" not in blob  # full secrets gone
    assert "****9876" in entry["stdout"] and "****pass" in entry["stdout"]  # last-4 shown
    assert "io_key" in entry["stdout"]  # field names (args) preserved
    assert "playground_example" in entry["stdout"]  # public username not masked
    assert "tee /media/pi/WIPPER/secrets.json" in entry["cmd"]


@pytest.mark.asyncio
async def test_full_stderr_surfaced_to_live_log_even_on_success() -> None:
    """stderr (e.g. esptool deprecation warnings) reaches the live CI feed even
    when the command exits 0 — previously stderr was only shown on failure."""
    tp = AsyncMock()
    tp.exec = AsyncMock(
        return_value=_result(
            0,
            stdout="Erasing flash memory (this may take a while)...\nFlash memory erased successfully in 17.7 seconds.",  # noqa: E501
            stderr="Warning: Deprecated: Command 'erase_flash' is deprecated. Use 'erase-flash' instead.",  # noqa: E501
        )
    )
    lines: list[str] = []
    ctx = _ctx(tp, device={}, emit=lines.append)
    await run_stages([{"type": "erase", "after": "no_reset"}], ctx)
    blob = "\n".join(lines)
    assert "Flash memory erased successfully" in blob  # erase progress now visible live
    assert "erase-flash' instead" in blob and "[stderr]" in blob  # deprecation warning surfaced


@pytest.mark.asyncio
async def test_log_level_filtered_uses_allow_list_for_live_feed() -> None:
    """log_level=filtered: the live feed shows only allow-list lines + a summary,
    but the flash.log transcript still captures EVERYTHING."""
    chip = (
        "esptool v5.2.0\nConnecting...\nChip is ESP32-S3 (revision v0.2)\n"
        "Some chatty internal detail line that is not notable\n"
        "Hash of data verified.\n"
    )
    tp = AsyncMock()
    tp.exec = AsyncMock(return_value=_result(0, stdout=chip, stderr="Warning: Deprecated: x"))
    lines: list[str] = []
    ctx = _ctx(tp, device={}, emit=lines.append, stream_log_level="filtered")
    await run_stages([{"type": "flash", "offset": "0x0"}], ctx)

    blob = "\n".join(lines)
    assert "Chip is ESP32-S3" in blob and "Hash of data verified" in blob  # allow-list kept
    assert "chatty internal detail" not in blob  # non-notable filtered out
    assert "Warning: Deprecated" not in blob  # stderr hidden on success
    # …but the downloadable transcript has the full output regardless of level
    txt = ctx.transcript_text()
    assert "chatty internal detail" in txt and "Warning: Deprecated" in txt


@pytest.mark.asyncio
async def test_emit_callback_receives_stage_progress() -> None:
    tp = _transport()
    lines: list[str] = []
    ctx = _ctx(tp, device={}, emit=lines.append)
    await run_stages([{"type": "erase", "after": "no_reset"}], ctx)
    assert any("stage 1/1: erase" in ln for ln in lines)
    assert any("erase via esptool" in ln for ln in lines)


# --------------------------------------------------------------------------- #
# print_boot_log stage                                                        #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_print_boot_log_surfaces_contents(monkeypatch: pytest.MonkeyPatch) -> None:
    import hil_controller.adapters.bench_stages as bs

    async def _fake_read(transport, *, msc_filter, globs):
        assert msc_filter == "QT_Py"
        return {"/tmp/hil-msc-sda/wipper_boot_out.txt": "Board: QT Py\nWipperSnapper v1.0"}

    monkeypatch.setattr(bs, "read_msc_files", _fake_read)
    lines: list[str] = []
    ctx = _ctx(_transport(), device={}, msc_filter="QT_Py", emit=lines.append)
    await run_stages([{"type": "print_boot_log"}], ctx)
    assert any("boot log: wipper_boot_out.txt" in ln for ln in lines)
    assert any("WipperSnapper v1.0" in ln for ln in lines)


@pytest.mark.asyncio
async def test_print_boot_log_tolerates_unstable_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    import hil_controller.adapters.bench_stages as bs

    async def _raise(*a, **k):
        raise bs.MscError("No medium found")

    async def _no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(bs, "read_msc_files", _raise)
    monkeypatch.setattr(bs.asyncio, "sleep", _no_sleep)
    lines: list[str] = []
    ctx = _ctx(_transport(), device={}, msc_filter="QT_Py", emit=lines.append)
    # best-effort: must NOT raise even though the drive never appears
    await run_stages([{"type": "print_boot_log", "attempts": 2}], ctx)
    assert any("boot log unavailable" in ln for ln in lines)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [True, False])
async def test_i2c_probe_requires_device_reply(monkeypatch, reply) -> None:
    import hil_controller.adapters.bench_stages as stages
    injector = AsyncMock()
    injector.wait_for_checkin.return_value = "test-dut"
    injector.probe.return_value = {
        "found": [0x12] if reply else [], "got_reply": reply, "payload_hex": "", "raw": ""
    }
    injector.add_mux.return_value = {"topic": "test"}
    monkeypatch.setattr(stages, "WsI2cProbeInjector", lambda **kw: injector)
    monkeypatch.setattr(stages.asyncio, "sleep", AsyncMock())
    ctx = _ctx(_transport(), protomq_host="127.0.0.1", protomq_port=1884)
    pipeline = [{"type": "inject_i2c_probe", "channels": [], "pin_scl": "D40", "pin_sda": "D41"}]
    if reply:
        await run_stages(pipeline, ctx)
        assert injector.probe.call_args.kwargs["pin_scl"] == "D40"
    else:
        with pytest.raises(StageError, match="no reply for: bus"):
            await run_stages(pipeline, ctx)


@pytest.mark.asyncio
async def test_generic_injection_uses_schema_json_and_publishes_encoded_bytes(monkeypatch):
    import hil_controller.adapters.ws_i2c_inject as module
    injector = AsyncMock()
    injector.b2d_topic = MagicMock(return_value="hil/ws-b2d/dut")
    monkeypatch.setattr(module, "WsI2cProbeInjector", lambda **kw: injector)
    encoder = AsyncMock(return_value={"hex": "aabb", "normalized": {"i2c": {}}})
    ctx = _ctx(_transport(), protomq_host="127.0.0.1", protomq_port=1884,
               encode_protobuf=encoder, protomq_uid="dut")
    payload = {"i2c": {"add": {"types": {"0": "T_ALTITUDE"}}}}
    await run_stages([{"type": "inject_protobuf", "payload_json": payload}], ctx)
    injector.wait_for_checkin.assert_not_awaited()
    encoder.assert_awaited_once_with(payload)
    injector._echo.assert_awaited_once_with("hil/ws-b2d/dut", bytes.fromhex("aabb"))


@pytest.mark.asyncio
async def test_generic_injection_rejects_ambiguous_payload():
    ctx = _ctx(_transport(), protomq_host="127.0.0.1", protomq_port=1884)
    with pytest.raises(StageError, match="exactly one"):
        await run_stages(
            [{"type": "inject_protobuf", "payload_hex": "aa", "payload_json": {}}], ctx
        )


@pytest.mark.asyncio
async def test_inject_after_verify_checkin_reuses_uid(monkeypatch):
    """#27: verify_checkin's v2 uid is reused, so inject_protobuf doesn't wait again."""
    import hil_controller.adapters.ws_i2c_inject as module

    injector = AsyncMock()
    injector.wait_for_checkin.return_value = "dut-uid-1"
    injector.b2d_topic = MagicMock(side_effect=lambda uid: f"hil/ws-b2d/{uid}")
    monkeypatch.setattr(module, "WsI2cProbeInjector", lambda **kw: injector)
    lines: list[str] = []
    ctx = _ctx(_transport(), protomq_host="127.0.0.1", protomq_port=1884, emit=lines.append)
    await run_stages(
        [
            {"type": "verify_checkin", "proto": "v2", "checkin_timeout_s": 1},
            {"type": "inject_protobuf", "payload_hex": "aabb"},
        ],
        ctx,
    )
    assert any("CHECKIN_VERDICT ok=true uid=dut-uid-1 proto=v2" in ln for ln in lines)
    # One wait (verify_checkin's); the inject published straight to the seen uid.
    assert injector.wait_for_checkin.await_count == 1
    injector._echo.assert_awaited_once_with("hil/ws-b2d/dut-uid-1", bytes.fromhex("aabb"))


@pytest.mark.asyncio
async def test_failed_verify_checkin_leaves_uid_unset(monkeypatch):
    import hil_controller.adapters.ws_i2c_inject as module

    injector = AsyncMock()
    injector.wait_for_checkin.return_value = None
    monkeypatch.setattr(module, "WsI2cProbeInjector", lambda **kw: injector)
    ctx = _ctx(_transport(), protomq_host="127.0.0.1", protomq_port=1884)
    await run_stages(
        [{"type": "verify_checkin", "proto": "v2", "checkin_timeout_s": 1, "soft": True}], ctx
    )
    assert not ctx.protomq_uid


# --------------------------------------------------------------------------- #
# A-6 (#23): fail fast when the DUT's serial node is absent
# --------------------------------------------------------------------------- #
class _CountingFlasher:
    """Counts every esptool-backed call enter_bootloader / recovery makes."""

    last_probe_text = ""

    def __init__(self, *, in_download: bool = False) -> None:
        self.calls: list[str] = []
        self.in_download = in_download

    async def is_in_download_mode(self, **kw):
        self.calls.append("probe")
        return self.in_download

    async def enter_download_mode(self, **kw):
        self.calls.append("touch")
        raise FlasherError("no download mode")

    async def force_download_via_reset(self, **kw):
        self.calls.append("reset")
        return False

    async def read_boot_log(self, **kw):
        self.calls.append("bootlog")
        return ""


def _absent_ctx(present_after: int | None = None):
    """A DUT whose by-path node is absent (until the *present_after*-th check)."""
    checks = {"n": 0}

    async def dut_exec(argv, **kw):
        if argv[:2] == ["test", "-e"]:
            checks["n"] += 1
            ok = present_after is not None and checks["n"] >= present_after
            return _result(0 if ok else 1)
        return _result(0)

    dut = _transport()
    dut.exec = AsyncMock(side_effect=dut_exec)
    ctx = _ctx(dut, hub=_transport(), device={"solenoid_channel": 4, "hub_port_path": "1-1.2"})
    flasher = _CountingFlasher()
    ctx.make_flasher = lambda which: flasher  # type: ignore[method-assign]
    return ctx, flasher


@pytest.mark.asyncio
async def test_absent_node_fails_fast_without_esptool(monkeypatch) -> None:
    from hil_controller.adapters import bench_stages as bs

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(bs.asyncio, "sleep", _instant)
    ctx, flasher = _absent_ctx()
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    with pytest.raises(StageError):
        await bs._stage_enter_bootloader({"type": "enter_bootloader"}, ctx)
    assert loop.time() - t0 < 30
    assert flasher.calls == []  # no esptool session against a missing tty


@pytest.mark.asyncio
async def test_absent_node_without_recovery_is_a_clear_error(monkeypatch) -> None:
    from hil_controller.adapters import bench_stages as bs

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(bs.asyncio, "sleep", _instant)
    ctx, flasher = _absent_ctx()
    with pytest.raises(StageError, match="absent .*recovery disabled"):
        await bs._stage_enter_bootloader({"type": "enter_bootloader", "power_cycle": False}, ctx)
    assert flasher.calls == []


@pytest.mark.asyncio
async def test_node_back_after_recovery_cycle_continues_the_ladder(monkeypatch) -> None:
    from hil_controller.adapters import bench_stages as bs

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(bs.asyncio, "sleep", _instant)
    # absent for the pre-check polls, present once the recovery power cycle ran
    ctx, flasher = _absent_ctx(present_after=20)
    with pytest.raises(FlasherError):
        await bs._stage_enter_bootloader({"type": "enter_bootloader", "node_wait_s": 2}, ctx)
    assert "reset" in flasher.calls  # the reset rung ran once the node was back


@pytest.mark.asyncio
async def test_launch_protomq_without_an_mqtt_port_fails_the_stage() -> None:
    """A-4 / #21: a broker that announced no MQTT port fails launch_protomq itself."""
    from hil_controller.adapters.bench_stages import _stage_launch_protomq

    ctx = _ctx(_transport())
    ctx.launch_protomq = AsyncMock(return_value=("192.168.1.169", 0))
    with pytest.raises(StageError, match="no MQTT port"):
        await _stage_launch_protomq({"type": "launch_protomq"}, ctx)
    assert not ctx.protomq_port


@pytest.mark.asyncio
async def test_serial_node_gone_needs_two_absent_reads(monkeypatch) -> None:
    """A-6 review: one absent read straight after a touch (node flapping) does
    not skip the reset rungs; two consecutive absent reads do."""
    from hil_controller.adapters import bench_stages as bs

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(bs.asyncio, "sleep", _instant)

    def ctx_with(reads: list[bool]):
        seq = iter(reads)

        async def dut_exec(argv, **kw):
            return _result(0 if next(seq) else 1)

        dut = _transport()
        dut.exec = AsyncMock(side_effect=dut_exec)
        return _ctx(dut, hub=_transport(), device={"hub_port_path": "1-1.2"}), dut

    ctx, dut = ctx_with([False, True])  # flap: absent, then back
    assert await bs._serial_node_gone(ctx, "/dev/serial/by-path/x") is False
    ctx, dut = ctx_with([False, False])
    assert await bs._serial_node_gone(ctx, "/dev/serial/by-path/x") is True
    ctx, dut = ctx_with([True])
    assert await bs._serial_node_gone(ctx, "/dev/serial/by-path/x") is False
    assert dut.exec.await_count == 1


@pytest.mark.asyncio
async def test_recovery_node_wait_polls_fast(monkeypatch) -> None:
    """A-6 review: the wait between the recovery power-on and the reset polls at
    ~50 ms (the ROM window is ~1-2 s), not 0.5 s; the default stays 0.5 s."""
    from hil_controller.adapters import bench_stages as bs

    sleeps: list[float] = []

    async def _record(s: float) -> None:
        sleeps.append(s)

    monkeypatch.setattr(bs.asyncio, "sleep", _record)
    ctx, _flasher = _absent_ctx(present_after=4)
    assert await bs._await_serial_node(ctx, "/dev/x", present=True, timeout_s=10, poll_s=0.05)
    assert sleeps == [0.05, 0.05, 0.05]
    sleeps.clear()
    ctx, _flasher = _absent_ctx(present_after=2)
    assert await bs._await_serial_node(ctx, "/dev/x", present=True, timeout_s=10)
    assert sleeps == [0.5]
