"""Bench robustness fixes from the 2026-12-09 display matrix (infra 4-10, 12-14)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import hil_controller.adapters.bench_stages as bs
from hil_controller.adapters.bench_stages import (
    BenchContext,
    StageError,
    _check_no_reset_after_checkin,
    _note_reset,
    _recorded_checkin,
    run_stages,
    validate_stages,
)
from hil_controller.adapters.checkin_recorder import CheckinRecorder, checkin_from_topic
from hil_controller.adapters.esp_image import (
    chip_flash_bytes_from_names,
    header_flash_bytes,
    image_flash_bytes,
    parse_size,
)
from hil_controller.adapters.esp_native_usb import (
    has_effective_power_control,
    prefer_esptool_over_uf2,
    s2_secrets_first,
)
from hil_controller.adapters.flashers.base import Artifact
from hil_controller.adapters.ws_checkin_identity import CheckinExpectation
from tests.test_board_identity_stages import ESP32_READ_MAC, FakeHost
from tests.test_board_identity_stages import _ctx as _id_ctx
from tests.test_esp_native_usb import APP, METRO, ROM_OTG, BenchPi
from tests.test_esp_native_usb import _ctx as _s2_ctx

MB = 1024 * 1024


def _lines(ctx: BenchContext) -> list[str]:
    """Capture the context's log lines (BenchContext.emit)."""
    lines: list[str] = []
    ctx.emit = lines.append
    return lines


def _ctx(tmp_path: Path, **kw: Any) -> BenchContext:
    ctx = BenchContext(
        dut_transport=AsyncMock(), hub_transport=AsyncMock(), flash_serial_port="/dev/ttyX",
        **kw,
    )
    ctx.log_lines = _lines(ctx)  # type: ignore[attr-defined]
    return ctx


# --------------------------------------------------------------------------- #
# #4 check-in recorder + no print_boot_log on boards without a drive          #
# --------------------------------------------------------------------------- #


def test_checkin_from_topic_matches_the_live_watchers():
    assert checkin_from_topic("u1/ws-d2b/feather-esp32-v211620524", "u1") == (
        "feather-esp32-v211620524", "v2",
    )
    assert checkin_from_topic("u1/ws-d2b/info", "u1") is None
    assert checkin_from_topic("u2/ws-d2b/x", "u1") is None
    v1 = "u1/wprsnpr/io-wipper-abc123/signals/device/pinConfigComplete"
    assert checkin_from_topic(v1, "u1") == ("io-wipper-abc123", "v1")
    assert checkin_from_topic("u1/wprsnpr/io-wipper-abc123/signals/device/pixel", "u1") is None


def test_recorder_keeps_times_and_ignores_retained():
    from tests.test_checkin_freshness import CHECKIN

    rec = CheckinRecorder("h", 1884)
    rec.record("u1/ws-d2b/old", retained=True, at=1.0, payload=CHECKIN)
    rec.record("u1/ws-d2b/board-a", at=5.0, payload=CHECKIN)
    rec.record("u1/ws-d2b/board-b", at=12.0, payload=CHECKIN)
    assert [c.uid for c in rec.checkins_since(0.0, "u1")] == ["board-a", "board-b"]
    assert [c.uid for c in rec.checkins_since(10.0, "u1")] == ["board-b"]


def test_recorded_checkin_after_the_reset_counts_before_the_watcher(tmp_path):
    """V2 76888327: checked in 22:47:41, watcher from 22:48:06. The recorder's
    check-in after the reset is accepted; one from before the reset is not."""
    from tests.test_checkin_freshness import CHECKIN

    rec = CheckinRecorder("h", 1884)
    rec.record(  # pre-reset session
        "mxd6c1209/ws-d2b/feather-esp32-v211620524", at=90.0, payload=CHECKIN
    )
    ctx = _ctx(tmp_path, checkin_recorder=rec, last_reset_at=100.0)
    exp = CheckinExpectation(mac="10:06:1C:18:CD:74")
    rejected: dict[str, str] = {}
    assert _recorded_checkin(ctx, "mxd6c1209", exp, "v2", True, rejected) is None
    rec.record("mxd6c1209/ws-d2b/feather-esp32-v211620524", at=115.0, payload=CHECKIN)
    rec.record("mxd6c1209/ws-d2b/some-other-board999999", at=120.0, payload=CHECKIN)
    got = _recorded_checkin(ctx, "mxd6c1209", exp, "v2", True, rejected)
    assert got == ("feather-esp32-v211620524", "v2")
    assert "some-other-board999999" in rejected
    assert any("recorded on the job broker" in line for line in ctx.log_lines)


async def test_print_boot_log_skipped_on_a_board_with_no_usb_drive(tmp_path):
    ctx = _ctx(tmp_path, msc_filter="usb-0:1.1.1.3:",
               device={"id": "v2", "model": "Feather ESP32 V2"})
    await bs._stage_print_boot_log({"type": "print_boot_log"}, ctx)
    assert any("has no USB drive" in line for line in ctx.log_lines)
    assert not any("drive not ready" in line for line in ctx.log_lines)


# --------------------------------------------------------------------------- #
# #5 serial capture released around esptool_rescue / uf2-msc                  #
# --------------------------------------------------------------------------- #


async def test_esptool_rescue_and_uf2_stages_release_the_serial_capture(tmp_path, monkeypatch):
    order: list[str] = []

    async def pause() -> None:
        order.append("pause")

    async def resume() -> None:
        order.append("resume")

    async def handler(stage: dict[str, Any], _ctx: BenchContext) -> None:
        order.append(f"{stage['type']}:{stage.get('flasher', '')}")

    for name in ("esptool_rescue", "flash", "print_boot_log"):
        monkeypatch.setitem(bs.STAGE_HANDLERS, name, handler)
    ctx = _ctx(tmp_path, pause_serial=pause, resume_serial=resume, native_usb_family="esp32s3")
    await run_stages(
        [
            {"type": "esptool_rescue", "action": "chip_id"},
            {"type": "flash", "flasher": "uf2-msc"},
            {"type": "print_boot_log"},
        ],
        ctx,
    )
    assert order == [
        "pause", "esptool_rescue:", "resume",
        "pause", "flash:uf2-msc", "resume",
        "print_boot_log:",
    ]


# --------------------------------------------------------------------------- #
# #6 S2 without effective power control: secrets first, one flash             #
# --------------------------------------------------------------------------- #


def test_effective_power_control_from_record_fields():
    assert has_effective_power_control({"solenoid_channel": 2})
    assert has_effective_power_control({"power_control": "um-hub"})
    assert not has_effective_power_control({"solenoid_channel": 2, "require_power_drop": 0})
    assert not has_effective_power_control({"id": "metro"})


def test_s2_secrets_first_reorders_the_ci_pipeline():
    folded = [
        {"type": "enter_bootloader", "entry": "native_usb"},
        {"type": "erase", "before": "no_reset", "after": "no_reset"},
        {"type": "flash", "offset": "0x0", "erase_all": True, "before": "no_reset",
         "after": "no_reset"},
        {"type": "verify", "before": "no_reset", "after": "no_reset"},
        {"type": "start_serial_log"},
        {"type": "power_cycle"},
        {"type": "write_secrets_msc"},
        {"type": "power_cycle"},
        {"type": "verify_checkin"},
    ]
    out, notes = s2_secrets_first(folded)
    assert [s["type"] for s in out] == [
        "launch_protomq", "write_secrets_msc", "enter_bootloader", "flash",
        "start_serial_log", "verify_checkin",
    ]
    flash = out[3]
    assert "erase_all" not in flash
    assert (flash["before"], flash["after"]) == ("no_reset", "watchdog_reset")
    assert notes and "old" in notes[0]
    # Shape that does not match: unchanged.
    plain = [{"type": "flash"}, {"type": "power_cycle"}]
    assert s2_secrets_first(plain)[0] == plain


def _fb_adapter(tmp_path: Path, device: dict[str, Any], **params: Any):
    from tests.test_firmware_bench import _adapter

    a = _adapter(tmp_path, **params)
    a.device = device
    return a


async def test_s2_secrets_first_needs_wipper_snapper_on_the_board(tmp_path, monkeypatch):
    import hil_controller.adapters.msc_secrets as msc

    stages = [
        {"type": "enter_bootloader", "entry": "native_usb"},
        {"type": "flash", "offset": "0x0", "erase_all": True},
        {"type": "power_cycle"},
        {"type": "write_secrets_msc"},
        {"type": "power_cycle"},
    ]
    metro = {"id": "metro", "model": "Metro ESP32-S2", "serial_port": "/dev/ttyACM0"}
    monkeypatch.setattr(bs.asyncio, "sleep", AsyncMock())
    a = _fb_adapter(tmp_path, metro, stages=stages)
    monkeypatch.setattr(
        msc, "read_msc_files", AsyncMock(return_value={"/m/wipper_boot_out.txt": "x"})
    )
    assert await a._decide_s2_secrets_first("/dev/ttyACM0") is True
    a._s2_secrets_first = True
    built = [s["type"] for s in a._build_stages(log_port="")]
    assert built.index("write_secrets_msc") < built.index("flash")
    assert built[0] == "launch_protomq"
    # CircuitPython / blank board: normal order.
    monkeypatch.setattr(msc, "read_msc_files", AsyncMock(return_value={}))
    assert await a._decide_s2_secrets_first("/dev/ttyACM0") is False
    # A record with a working power switch keeps the normal order (auto).
    b = _fb_adapter(tmp_path, {**metro, "solenoid_channel": 2}, stages=stages)
    assert b._s2_secrets_first_wanted(stages) is False
    c = _fb_adapter(tmp_path, {**metro, "solenoid_channel": 2}, stages=stages,
                    s2_secrets_first=True)
    assert c._s2_secrets_first_wanted(stages) is True


# --------------------------------------------------------------------------- #
# #7 UART-bridge boards: no touch, esptool reset on every session             #
# --------------------------------------------------------------------------- #


async def test_uart_bridge_board_gets_no_touch_and_default_reset(tmp_path):
    host = FakeHost(ESP32_READ_MAC)
    ctx = _id_ctx(
        host, AsyncMock(), tmp_path, verify_identity="off",
        device={"id": "v2", "usb": {"vid": "1a86", "pid": "55d4"}},
    )
    await run_stages(
        [
            {"type": "enter_bootloader"},
            {"type": "erase", "before": "no_reset", "after": "no_reset"},
            {"type": "flash", "offset": "0x0", "before": "no_reset", "after": "no_reset"},
            {"type": "verify", "before": "no_reset", "after": "hard_reset"},
        ],
        ctx,
    )
    assert ctx.uart_bridge
    assert not any(a[0] == "stty" for a in host.argvs)
    sessions = host.esptool()
    assert len(sessions) == 3  # no flash_id probe at 921600 before them
    for argv in sessions:
        assert argv[argv.index("--before") + 1] == "default_reset"


async def test_native_board_keeps_no_reset(tmp_path):
    host = FakeHost(ESP32_READ_MAC)
    ctx = _id_ctx(host, AsyncMock(), tmp_path, verify_identity="off",
                  device={"id": "s3", "usb": {"vid": "303a", "pid": "1001"}})
    await run_stages(
        [{"type": "flash", "offset": "0x0", "before": "no_reset", "after": "no_reset"}], ctx
    )
    argv = host.esptool()[0]
    assert argv[argv.index("--before") + 1] == "no_reset" and not ctx.uart_bridge


# --------------------------------------------------------------------------- #
# #8 verify after a flash that booted the app                                 #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("after", [None, "hard_reset", "watchdog_reset", "watchdog-reset"])
def test_verify_after_a_booting_flash_is_refused(after):
    flash: dict[str, Any] = {"type": "flash", "before": "default_reset"}
    if after:
        flash["after"] = after
    with pytest.raises(StageError, match=r"stage 1 \(verify\) follows stage 0 \(flash\)"):
        validate_stages([flash, {"type": "verify"}])


def test_verify_after_a_no_reset_flash_and_opt_out_pass():
    validate_stages([{"type": "flash", "after": "no_reset"}, {"type": "verify"}])
    validate_stages([{"type": "flash"}, {"type": "verify", "allow_after_reset": True}])
    # A later no-reset write re-arms the verify.
    validate_stages([{"type": "flash"}, {"type": "flash", "after": "no_reset"},
                     {"type": "verify"}])
    # Default stage lists stay valid.
    from hil_controller.adapters.bench_stages import DEFAULT_FLASH_STAGES
    from hil_controller.adapters.esp_native_usb import native_usb_flash_stages

    validate_stages(DEFAULT_FLASH_STAGES)
    validate_stages(native_usb_flash_stages("esp32s3"))
    validate_stages(native_usb_flash_stages("esp32s2"))


# --------------------------------------------------------------------------- #
# #9 Wi-Fi fallback / refusal                                                 #
# --------------------------------------------------------------------------- #


async def test_secrets_stage_refuses_an_empty_ssid(tmp_path):
    ctx = _ctx(tmp_path, protomq_host="h", protomq_port=1884,
               secrets={"IO_USERNAME": "u", "IO_KEY": "k"})
    with pytest.raises(StageError, match="no Wi-Fi SSID"):
        await bs._stage_write_secrets_msc({"type": "write_secrets_msc"}, ctx)
    # secrets_extra with its own network, or the opt-out, passes the check.
    extra = {"network_type_wifi": {"network_ssid": "lab", "network_password": "x"}}
    bs._require_wifi({"secrets_extra": extra}, ctx, "t")
    bs._require_wifi({"allow_no_wifi": True}, ctx, "t")


def test_api_job_without_wifi_gets_the_bench_wifi(tmp_path, monkeypatch):
    from hil_controller import config

    class _Cfg:
        bench_wifi_ssid = "bench-wifi"
        bench_wifi_password = "changeme"

    monkeypatch.setattr(config, "get_settings", _Cfg)
    a = _fb_adapter(tmp_path, {"id": "d", "serial_port": "/dev/ttyACM0"},
                    stages=[{"type": "flash"}, {"type": "write_secrets_msc"}])
    a.secrets = {}
    a._build_stages(log_port="")
    assert a.secrets["WIFI_SSID"] == "bench-wifi"
    assert a.secrets["WIFI_PASSWORD"] == "changeme"
    # No bench Wi-Fi either: refused while building, before any hardware moves.
    _Cfg.bench_wifi_ssid = ""
    a.secrets = {}
    with pytest.raises(StageError, match="no Wi-Fi SSID"):
        a._build_stages(log_port="")
    # A job's own Wi-Fi is kept.
    a.secrets = {"WIFI_SSID": "mine", "WIFI_PASSWORD": "p"}
    a._build_stages(log_port="")
    assert a.secrets["WIFI_SSID"] == "mine"


# --------------------------------------------------------------------------- #
# #10 teardown: power off before the broker stops                             #
# --------------------------------------------------------------------------- #


async def test_teardown_powers_off_before_stopping_protomq(tmp_path):
    from tests.test_firmware_bench import _adapter

    a = _adapter(tmp_path)
    order: list[str] = []

    class _Proto:
        async def stop(self) -> None:
            order.append("protomq stop")

    async def power_off() -> None:
        order.append("power off")

    a._protomq = _Proto()
    a._power_off_dut = power_off  # type: ignore[method-assign]
    await a._teardown()
    assert order == ["power off", "protomq stop"]


# --------------------------------------------------------------------------- #
# #12 no reset after check-in                                                 #
# --------------------------------------------------------------------------- #


async def test_reset_after_checkin_fails_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(bs.asyncio, "sleep", AsyncMock())
    log = tmp_path / "serial.log"
    log.write_text("boot\nCompleted checkin process!\n")
    ctx = _ctx(tmp_path, serial_log_path=str(log))
    ctx.checkin_serial_offset = log.stat().st_size
    with log.open("a") as fh:
        fh.write("E (123) task_wdt: Task watchdog got triggered.\nrst:0xc (SW_CPU_RESET)\n")
    with pytest.raises(StageError, match="rebooted after it checked in"):
        await _check_no_reset_after_checkin(ctx)
    # Opt out per job.
    ctx.assert_no_reset_after_checkin = False
    await _check_no_reset_after_checkin(ctx)


async def test_deliberate_reset_disarms_the_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(bs.asyncio, "sleep", AsyncMock())
    log = tmp_path / "serial.log"
    log.write_text("checked in\n")
    ctx = _ctx(tmp_path, serial_log_path=str(log))
    for stage in ({"type": "power_cycle"}, {"type": "inject_pixelwrite"},
                  {"type": "inject_protobuf", "expect_reset": True}):
        ctx.checkin_serial_offset = 0
        _note_reset(stage, ctx)
        assert ctx.checkin_serial_offset is None
    ctx.checkin_serial_offset = 0
    _note_reset({"type": "inject_protobuf"}, ctx)
    assert ctx.checkin_serial_offset == 0
    log.write_text("checked in\n[display] Writing message: hi\n")
    await _check_no_reset_after_checkin(ctx)
    assert any("RESET_AFTER_CHECKIN_VERDICT ok=true" in line for line in ctx.log_lines)


# --------------------------------------------------------------------------- #
# #13 UF2 on a native ESP32-S2/S3                                             #
# --------------------------------------------------------------------------- #


def test_uf2_stages_become_the_esptool_path_for_a_bin():
    stages = [
        {"type": "power_cycle"},
        {"type": "flash", "flasher": "uf2-msc"},
        {"type": "write_secrets_msc"},
    ]
    out, notes = prefer_esptool_over_uf2(stages, "esp32s2", "/fw/x.fatfs.combined.bin")
    assert [s["type"] for s in out] == [
        "power_cycle", "enter_bootloader", "flash", "write_secrets_msc",
    ]
    assert out[2]["erase_all"] is True and out[2].get("flasher") is None
    assert notes
    # A .uf2 stays on the UF2 route (esptool cannot write it).
    assert prefer_esptool_over_uf2(stages, "esp32s2", "/fw/x.uf2")[0] == stages
    assert prefer_esptool_over_uf2(stages, None, "/fw/x.bin")[0] == stages


async def test_uf2_on_an_s2_in_its_rom_fails_fast():
    pi = BenchPi(ROM_OTG)
    ctx = _s2_ctx(pi, dict(METRO))
    with pytest.raises(StageError, match="ROM download mode"):
        await run_stages([{"type": "flash", "flasher": "uf2-msc"}], ctx)
    assert not any(c[0] == "stty" for c in pi.calls)
    # An app on USB: the UF2 route is tried as before (no refusal here).
    ctx2 = _s2_ctx(BenchPi(APP), dict(METRO))
    await bs._guard_uf2_on_native_esp({"flasher": "uf2-msc"}, ctx2)


# --------------------------------------------------------------------------- #
# #14 image header flash size vs the chip's flash                             #
# --------------------------------------------------------------------------- #


def _image(tmp_path: Path, *, code: int, at: int = 0, name: str = "fw.bin") -> Path:
    data = bytearray(b"\xff" * (at + 0x100))
    data[at : at + 4] = bytes([0xE9, 0x03, 0x02, (code << 4) | 0x0F])
    p = tmp_path / name
    p.write_bytes(bytes(data))
    return p


def test_header_and_name_parsing(tmp_path):
    assert header_flash_bytes(bytes([0xE9, 3, 2, 0x3F])) == 8 * MB
    assert header_flash_bytes(bytes([0xE9, 3, 2, 0x2F])) == 4 * MB
    assert header_flash_bytes(b"\xff\xff\xff\xff") is None
    # ESP32-S3 combined: bootloader header at 0x0; ESP32 / S2: at 0x1000.
    assert image_flash_bytes(_image(tmp_path, code=3), chip="esp32s3") == (8 * MB, 0)
    s2 = _image(tmp_path, code=2, at=0x1000, name="s2.bin")
    assert image_flash_bytes(s2, chip="esp32s2") == (4 * MB, 0x1000)
    assert image_flash_bytes(s2) == (4 * MB, 0x1000)  # chip unknown: probed
    # An app at 0x10000: its own header.
    assert image_flash_bytes(_image(tmp_path, code=3, name="app.bin"),
                             image_offset=0x10000, chip="esp32s3") == (8 * MB, 0)
    assert chip_flash_bytes_from_names({"build_target": "qtpy_esp32s3_n4r2"}) == 4 * MB
    assert chip_flash_bytes_from_names({"model": "QT Py ESP32-S3 N8R2"}) == 8 * MB
    assert chip_flash_bytes_from_names({"model": "Metro ESP32-S2"}) is None
    assert parse_size("4MB") == 4 * MB and parse_size(16) == 16 * MB
    with pytest.raises(ValueError):
        parse_size("lots")


async def test_flash_refuses_an_image_bigger_than_the_chip(tmp_path):
    """The bench case: an 8MB-header qtpy_esp32s3 app on a 4MB QT Py ESP32-S3."""
    fw = _image(tmp_path, code=3)
    host = FakeHost(ESP32_READ_MAC)
    ctx = _id_ctx(
        host, AsyncMock(), tmp_path, verify_identity="off",
        device={"id": "qtpy", "build_target": "qtpy_esp32s3_n4r2", "chip": "esp32s3"},
        local_firmware_path=str(fw), chip_flash_bytes=4 * MB,
    )
    with pytest.raises(StageError, match="asks for 8MB flash .* chip has 4MB"):
        await run_stages([{"type": "flash", "offset": "0x0"}], ctx)
    assert host.writes() == []
    # Opt-in: esptool rewrites the header.
    ctx.patch_flash_size = True
    await run_stages([{"type": "flash", "offset": "0x0"}], ctx)
    argv = host.writes()[0]
    assert argv[argv.index("--flash_size") + 1] == "4MB"


async def test_flash_size_fits_or_unknown_passes(tmp_path):
    fw = _image(tmp_path, code=2)
    host = FakeHost(ESP32_READ_MAC)
    ctx = _id_ctx(host, AsyncMock(), tmp_path, verify_identity="off",
                  device={"id": "q", "chip": "esp32s3"}, local_firmware_path=str(fw),
                  chip_flash_bytes=8 * MB)
    lines = _lines(ctx)
    await run_stages([{"type": "flash", "offset": "0x0"}], ctx)
    assert "--flash_size" not in host.writes()[0]
    ctx.chip_flash_bytes = None
    await run_stages([{"type": "flash", "offset": "0x0"}], ctx)
    assert any("flash size is unknown" in line for line in lines)


def test_flash_size_flag_spelled_for_esptool_v5():
    from hil_controller.adapters.flashers.esptool import spell_esptool_argv

    assert spell_esptool_argv(["write_flash", "--flash_size", "4MB"], "v5") == [
        "write-flash", "--flash-size", "4MB",
    ]


def test_firmware_bench_reads_the_chip_size(tmp_path):
    a = _fb_adapter(tmp_path, {"id": "q", "build_target": "qtpy_esp32s3_n4r2"})
    assert a._chip_flash_bytes() == 4 * MB
    b = _fb_adapter(tmp_path, {"id": "q"}, chip_flash_size="8MB")
    assert b._chip_flash_bytes() == 8 * MB
    assert _fb_adapter(tmp_path, {"id": "m", "model": "Metro ESP32-S2"})._chip_flash_bytes() is None


class _ProbeHost(FakeHost):
    """esptool's download-mode probe (flash_id) reports the chip's flash size."""

    def __init__(self, flash_mb: int) -> None:
        super().__init__(ESP32_READ_MAC)
        self.flash_mb = flash_mb

    async def exec(self, argv: list[str], **kw: Any) -> Any:
        if "flash_id" in argv:
            self.argvs.append(list(argv))
            from tests.test_board_identity_stages import _result

            return _result(0, stdout=(
                "Chip type:          ESP32-S3 (QFN56) (revision v0.2)\n"
                "MAC:                f4:12:fa:5a:35:b4\n"
                f"Detected flash size: {self.flash_mb}MB\n"
            ))
        return await super().exec(argv, **kw)


async def test_the_qtpy_incident_is_caught_from_the_probe(tmp_path):
    """The bench case, as recorded: "QT Py ESP32-S3 No PSRAM", build target
    qtpy_esp32s3 (no module code), an 8MB-header app. The enter_bootloader
    probe's "Detected flash size: 4MB" is enough to refuse it."""
    fw = _image(tmp_path, code=3)
    host = _ProbeHost(4)
    ctx = _id_ctx(
        host, AsyncMock(), tmp_path, verify_identity="off",
        device={"id": "mcu-feather-eink-29-rbw", "model": "QT Py ESP32-S3 No PSRAM",
                "build_target": "qtpy_esp32s3", "chip": "esp32s3"},
        local_firmware_path=str(fw),
    )
    with pytest.raises(StageError, match="asks for 8MB flash .* chip has 4MB"):
        await run_stages(
            [{"type": "enter_bootloader"},
             {"type": "flash", "offset": "0x0", "before": "no_reset", "after": "no_reset"}],
            ctx,
        )
    assert ctx.chip_flash_bytes == 4 * MB
    assert host.writes() == []


async def test_patch_refused_where_esptool_would_not_rewrite_the_header(tmp_path):
    """esptool only patches a header written at the chip's bootloader offset: an
    app at 0x10000 would be written unchanged, so the opt-in cannot help."""
    fw = _image(tmp_path, code=3, name="app.bin")
    host = FakeHost(ESP32_READ_MAC)
    ctx = _id_ctx(
        host, AsyncMock(), tmp_path, verify_identity="off",
        device={"id": "q", "chip": "esp32s3"}, local_firmware_path=str(fw),
        chip_flash_bytes=4 * MB, patch_flash_size=True,
        artifact=Artifact(path="/tmp/hil/job/app.bin", kind="bin", offset=0x10000),
    )
    with pytest.raises(StageError, match="patch_flash_size cannot fix it here"):
        await run_stages([{"type": "flash"}], ctx)
    assert host.writes() == []


def test_module_code_in_parentheses():
    assert chip_flash_bytes_from_names({"model": "QT Py ESP32-S3 (N4R2)"}) == 4 * MB


async def test_reset_markers_include_the_ws_boot_banner(tmp_path, monkeypatch):
    monkeypatch.setattr(bs.asyncio, "sleep", AsyncMock())
    for line in (
        "2026-12-09T22:25:22.924+00:00  [ws:boot] build=2.0.0-alpha.1+8dcdba4d.831",
        "2026-12-09T22:25:22.929+00:00  ESP Reset Reason: PowerOn",
        "Rebooting...",
    ):
        log = tmp_path / "serial.log"
        log.write_text("checked in\n")
        ctx = _ctx(tmp_path, serial_log_path=str(log))
        ctx.checkin_serial_offset = log.stat().st_size
        with log.open("a") as fh:
            fh.write(line + "\n")
        with pytest.raises(StageError, match="rebooted after it checked in"):
            await _check_no_reset_after_checkin(ctx)


def test_secrets_first_checks_the_boot_out_mac(tmp_path):
    from hil_controller.adapters.bench_stages import WrongBoardError

    metro = {"id": "metro", "model": "Metro ESP32-S2", "mac": "60:55:f9:da:ba:72"}
    a = _fb_adapter(tmp_path, metro)
    a._check_secrets_first_identity("MAC Address: 60:55:F9:DA:BA:72\n")  # match
    with pytest.raises(WrongBoardError, match="says MAC 84:F7:03:EF:BF:BA"):
        a._check_secrets_first_identity("MAC Address: 84:F7:03:EF:BF:BA\n")
    b = _fb_adapter(tmp_path, metro, verify_identity="off")
    b._check_secrets_first_identity("MAC Address: 84:F7:03:EF:BF:BA\n")
