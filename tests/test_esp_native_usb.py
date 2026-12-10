"""Native-USB ESP32-S2/S3 flashing: 1200-baud touch entry, no-reset steps, one
final watchdog reset, host-local esptool, and the esptool v4/v5 spelling.

Regression cover for the 2026-12-09 smoke: the Metro ESP32-S2 lost download mode
between separate esptool sessions, and a ``default_reset`` after the erase left
the blank chip off USB.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from hil_controller.adapters import esp_native_usb as enu
from hil_controller.adapters.arduino_ws_exec import ArduinoWsExecAdapter
from hil_controller.adapters.bench_stages import (
    BenchContext,
    DutLostError,
    HostUsbWedgedError,
    StageError,
    _recover_download_via_hub,
    default_stages_for,
    run_stages,
)
from hil_controller.adapters.flashers.base import Artifact
from hil_controller.adapters.flashers.esptool import (
    EsptoolFlasher,
    esptool_cli_style,
    spell_esptool_argv,
)
from hil_controller.hosts.base import ExecResult

BUSID = "1-1.1.3"
BY_PATH = "/dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.3:1.0"
METRO = {
    "id": "mcu-metro-lcd-16x2",
    "model": "Metro ESP32-S2",
    "flasher": "esptool",
    "hub_port_path": BUSID,
    "solenoid_channel": 2,
    "serial_port": BY_PATH,
    # Recorded identity: firmware-bench enforces it before the first write
    # (verify_identity auto), so these tests run the production path.
    "mac": "60:55:f9:da:ba:72",
}
#: What the fake esptool prints for ``read-mac`` (the board above).
METRO_READ_MAC = (
    "Chip type:          ESP32-S2FNR2 (revision v0.0)\nMAC:                60:55:f9:da:ba:72\n"
)

# USB identities as sysfs shows them
APP = ("239a", "80df", ["02", "0a", "08"])  # WipperSnapper: CDC + MSC
ROM_OTG = ("303a", "0002", ["02", "0a"])  # S2 ROM download over USB-OTG
TINYUF2 = ("239a", "00df", ["08"])  # mass storage only
JTAG = ("303a", "1001", ["02", "0a", "ff"])


async def _instant(_s: float) -> None:
    return None


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(enu.asyncio, "sleep", _instant)
    import hil_controller.adapters.bench_stages as bs
    import hil_controller.adapters.flashers.esptool as et

    monkeypatch.setattr(bs.asyncio, "sleep", _instant)
    monkeypatch.setattr(et.asyncio, "sleep", _instant)


def _r(exit_status: int = 0, stdout: str = "", stderr: str = "") -> MagicMock:
    r = MagicMock(spec=ExecResult)
    r.exit_status = exit_status
    r.stdout = stdout
    r.stderr = stderr
    return r


class BenchPi:
    """The DUT's bench host: sysfs at BUSID changes as the board is touched."""

    def __init__(
        self,
        state: tuple[str, str, list[str]] | None,
        *,
        after_touch: tuple[str, str, list[str]] | None = ROM_OTG,
        by_path: bool = True,
        esptool_version: str = "esptool v5.7.0\n5.7.0",
    ) -> None:
        self.state = state
        self.after_touch = after_touch
        self.by_path = by_path
        self.esptool_version = esptool_version
        self.calls: list[list[str]] = []
        self.exec = AsyncMock(side_effect=self._exec)
        self.copy_to = AsyncMock(return_value=None)
        self.copy_from = AsyncMock(return_value=None)

    async def _exec(self, argv: list[str], **_kw: Any) -> MagicMock:
        self.calls.append(list(argv))
        joined = " ".join(argv)
        if argv[:1] == ["stty"]:
            self.state = self.after_touch
            return _r(0)
        if "idVendor" in joined:
            if self.state is None:
                return _r(0, "absent\n")
            vid, pid, classes = self.state
            return _r(0, f"vid={vid} pid={pid}\n" + "".join(f"class={c}\n" for c in classes))
        if "/tty/tty" in joined:
            return _r(0, f"/sys/bus/usb/devices/{BUSID}:1.0/tty/ttyACM0\n" if self.state else "")
        if argv[:2] == ["test", "-e"]:
            return _r(0 if (self.by_path and self.state is not None) else 1)
        if argv[1:4] == ["-m", "esptool", "version"]:
            return _r(0, self.esptool_version)
        if argv[1:3] == ["-m", "esptool"] and argv[-1] in ("read-mac", "read_mac"):
            return _r(0, METRO_READ_MAC)
        if argv[1:3] == ["-m", "esptool"]:
            # esptool prints the chip and its MAC when it connects, in every session
            return _r(0, METRO_READ_MAC + "Wrote 1000 bytes\nHash of data verified.\n")
        return _r(0)

    def sessions(self) -> list[list[str]]:
        """Every esptool session, the board-identity read-mac included."""
        return [c for c in self.calls if c[1:3] == ["-m", "esptool"] and c[3:4] != ["version"]]

    def esptool(self) -> list[list[str]]:
        """esptool sessions other than the board-identity read (see :meth:`reads`)."""
        return [c for c in self.sessions() if c[-1] not in ("read-mac", "read_mac")]

    def reads(self) -> list[list[str]]:
        """The board-identity ``read-mac`` sessions."""
        return [c for c in self.sessions() if c[-1] in ("read-mac", "read_mac")]


def _ctx(pi: BenchPi, device: dict[str, Any], **kw: Any) -> BenchContext:
    # Production default (auto: enforced when the record has a MAC). Pinned
    # sequences use pi.esptool(), which leaves the identity read-mac out;
    # pi.reads() / pi.sessions() show it.
    kw.setdefault("verify_identity", "auto")
    return BenchContext(
        dut_transport=pi,
        hub_transport=pi,
        flash_serial_port=device.get("serial_port", ""),
        device=device,
        artifact=Artifact(path="/tmp/hil/j/firmware.bin", kind="combined_bin", offset=0),
        native_usb_family=enu.native_usb_family(device),
        **kw,
    )


# --------------------------------------------------------------------------- #
# family detection + default stages
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("device", "chip", "family"),
    [
        ({"model": "Metro ESP32-S2"}, None, "esp32s2"),
        ({"build_target": "metroesp32s2"}, None, "esp32s2"),
        ({"build_target": "qtpy_esp32s3"}, None, "esp32s3"),
        ({"model": "Feather ESP32-S3 Reverse TFT"}, None, "esp32s3"),
        ({"model": "anything"}, "esp32s2", "esp32s2"),
        ({"model": "Feather HUZZAH32 ESP32"}, None, None),
        ({"model": "Feather ESP32-S2", "usb": {"vid": "10c4", "pid": "ea60"}}, None, None),
        ({"model": "Pico W"}, "auto", None),
    ],
)
def test_native_usb_family(device, chip, family) -> None:
    assert enu.native_usb_family(device, chip) == family


def test_default_stages_s2_is_one_esptool_session_ending_in_watchdog_reset() -> None:
    stages = default_stages_for(METRO)
    assert [s["type"] for s in stages] == ["enter_bootloader", "flash", "power_cycle"]
    flash = stages[1]
    assert flash["erase_all"] is True
    assert (flash["before"], flash["after"]) == ("no_reset", "watchdog_reset")
    assert stages[0]["entry"] == "native_usb"


def test_default_stages_s3_keeps_chain_with_watchdog_reset_last() -> None:
    stages = default_stages_for({"model": "QT Py ESP32-S3", "flasher": "esptool"})
    esptool = [s for s in stages if s["type"] in ("erase", "flash", "verify")]
    assert [s["before"] for s in esptool] == ["no_reset"] * 3
    assert [s["after"] for s in esptool] == ["no_reset", "no_reset", "watchdog_reset"]


def test_default_stages_non_native_unchanged() -> None:
    stages = default_stages_for({"model": "Feather HUZZAH32", "flasher": "esptool"})
    assert stages[0] == {"type": "enter_bootloader"}
    assert all("watchdog_reset" != s.get("after") for s in stages)


def test_live_topology_metro_s2_uses_native_usb_cycle() -> None:
    topo = yaml.safe_load(Path("run/topology.yaml").read_text(encoding="utf-8"))
    metro = next(d for d in topo["devices"] if d["id"] == "mcu-metro-lcd-16x2")
    assert metro["flasher"] == "esptool"
    assert enu.native_usb_family(metro) == "esp32s2"
    assert default_stages_for(metro)[1]["erase_all"] is True


def test_reset_after_erase_is_refused_on_native_usb() -> None:
    bad = [{"type": "erase", "before": "no_reset"}, {"type": "flash", "before": "default_reset"}]
    with pytest.raises(ValueError, match="needs manual BOOT\\+RESET"):
        enu.check_no_reset_after_erase(bad, "esp32s2")
    with pytest.raises(ValueError, match="stage 1"):
        enu.check_no_reset_after_erase(
            [{"type": "flash", "erase_all": True}, {"type": "verify", "before": "usb_reset"}],
            "esp32s3",
        )
    enu.check_no_reset_after_erase(bad, None)  # non-native: allowed
    bad[0]["after"] = "no_reset"
    bad[1]["allow_reset_after_erase"] = True
    enu.check_no_reset_after_erase(bad, "esp32s2")  # explicit opt-out
    enu.check_no_reset_after_erase([{"type": "flash", "before": "default_reset"}], "esp32s2")


# --------------------------------------------------------------------------- #
# USB mode detection
# --------------------------------------------------------------------------- #


def test_classify_usb() -> None:
    assert enu.classify_usb(*ROM_OTG) == enu.ROM
    assert enu.classify_usb(*JTAG) == enu.USB_JTAG
    assert enu.classify_usb(*TINYUF2) == enu.UF2
    assert enu.classify_usb(*APP) == enu.APP
    assert enu.classify_usb("", "", []) == enu.ABSENT


async def test_usb_mode_reads_sysfs() -> None:
    assert (await enu.usb_mode(BenchPi(APP), BUSID)).kind == enu.APP
    mode = await enu.usb_mode(BenchPi(ROM_OTG), BUSID)
    assert (mode.kind, mode.vid, mode.pid) == (enu.ROM, "303a", "0002")
    assert (await enu.usb_mode(BenchPi(None), BUSID)).kind == enu.ABSENT
    assert (await enu.usb_mode(BenchPi(APP), None)).kind == enu.UNKNOWN


# --------------------------------------------------------------------------- #
# entry: touch -> ROM / TinyUF2 / still app / blank
# --------------------------------------------------------------------------- #


async def _touch_into(pi: BenchPi):
    async def touch(port: str) -> None:
        await pi.exec(["stty", "-F", port, "1200"])

    return touch


async def test_entry_touch_lands_in_rom_and_resolves_tty_without_by_path() -> None:
    pi = BenchPi(APP, after_touch=ROM_OTG, by_path=False)
    mode, port = await enu.enter_rom_download(
        pi, port=BY_PATH, busid=BUSID, touch=await _touch_into(pi)
    )
    assert mode.kind == enu.ROM
    assert port == "/dev/ttyACM0"  # by USB location: the by-path link is not there yet
    assert pi.esptool() == []  # no esptool session during entry
    # the touch, too, found the tty by USB location
    assert [c for c in pi.calls if c[0] == "stty"] == [["stty", "-F", "/dev/ttyACM0", "1200"]]


async def test_entry_already_in_rom_does_not_touch() -> None:
    pi = BenchPi(ROM_OTG)
    mode, port = await enu.enter_rom_download(
        pi, port=BY_PATH, busid=BUSID, touch=await _touch_into(pi)
    )
    assert (mode.kind, port) == (enu.ROM, BY_PATH)
    assert not any(c[0] == "stty" for c in pi.calls)


async def test_entry_landing_in_tinyuf2_without_strap_says_what_to_do() -> None:
    pi = BenchPi(APP, after_touch=TINYUF2)
    with pytest.raises(enu.NativeUsbEntryError, match="TinyUF2") as info:
        await enu.enter_rom_download(pi, port=BY_PATH, busid=BUSID, touch=await _touch_into(pi))
    assert "uf2-msc" in str(info.value) and not info.value.blank


async def test_entry_tinyuf2_with_boot_strap_cold_boots_into_rom() -> None:
    pi = BenchPi(APP, after_touch=TINYUF2)
    strapped: list[bool] = []

    async def strap() -> None:
        strapped.append(True)
        pi.state = ROM_OTG

    mode, _ = await enu.enter_rom_download(
        pi, port=BY_PATH, busid=BUSID, touch=await _touch_into(pi), strap=strap
    )
    assert strapped == [True] and mode.kind == enu.ROM


async def test_blank_board_fails_with_manual_boot_reset() -> None:
    pi = BenchPi(None)
    with pytest.raises(enu.NativeUsbEntryError, match="needs manual BOOT\\+RESET") as info:
        await enu.enter_rom_download(pi, port=BY_PATH, busid=BUSID, touch=await _touch_into(pi))
    assert info.value.blank
    assert not any(c[0] == "stty" for c in pi.calls)  # a touch cannot work without an app


async def test_app_that_ignores_the_touch_fails_after_attempts() -> None:
    pi = BenchPi(APP, after_touch=APP)
    with pytest.raises(enu.NativeUsbEntryError, match="still app"):
        await enu.enter_rom_download(
            pi, port=BY_PATH, busid=BUSID, touch=await _touch_into(pi), attempts=2,
            touch_settle_s=0,
        )
    assert sum(c[0] == "stty" for c in pi.calls) == 2


# --------------------------------------------------------------------------- #
# whole pipelines: the exact esptool command lines
# --------------------------------------------------------------------------- #


async def test_s2_default_pipeline_is_one_session_no_default_reset_v5_spelling() -> None:
    pi = BenchPi(APP, after_touch=ROM_OTG)
    ctx = _ctx(pi, METRO, esptool_cli="auto")
    stages = [s for s in default_stages_for(METRO) if s["type"] != "power_cycle"]
    await run_stages(stages, ctx)
    esptool = pi.esptool()
    assert len(esptool) == 1, esptool  # no probe, no separate erase / verify session
    argv = esptool[0]
    assert argv[argv.index("--before") + 1] == "no-reset"
    assert argv[argv.index("--after") + 1] == "watchdog-reset"
    assert argv[-4:] == ["write-flash", "--erase-all", "0x0", "/tmp/hil/j/firmware.bin"]
    assert argv[argv.index("--port") + 1] == BY_PATH
    assert not any("default" in a for c in pi.calls for a in c)
    # The enforced identity check (#52) runs NO session of its own on the S2's
    # USB-OTG ROM (a separate read-mac dropped the Metro off USB, job 4d1ffabb):
    # the single write session is the only esptool session, and its own connect
    # output (chip + MAC) is checked against the record after it.
    assert pi.sessions() == [argv]
    assert pi.reads() == []
    assert ctx.identity_checked and ctx.identity_deferred_mode == ""
    assert ctx.dut_mac == "60:55:f9:da:ba:72"


async def test_s2_pipeline_legacy_spelling_on_esptool_v4() -> None:
    pi = BenchPi(ROM_OTG, esptool_version="esptool.py v4.8.1\n4.8.1")
    ctx = _ctx(pi, METRO, esptool_cli="auto")
    await run_stages([s for s in default_stages_for(METRO) if s["type"] != "power_cycle"], ctx)
    argv = pi.esptool()[0]
    assert argv[argv.index("--before") + 1] == "no_reset"
    assert argv[argv.index("--after") + 1] == "watchdog_reset"
    assert "write_flash" in argv


async def test_s3_pipeline_command_lines() -> None:
    s3 = {"id": "qtpy", "model": "QT Py ESP32-S3", "flasher": "esptool", "hub_port_path": BUSID,
          "serial_port": BY_PATH}
    pi = BenchPi(JTAG)
    ctx = _ctx(pi, s3, esptool_cli="legacy")
    await run_stages([s for s in default_stages_for(s3) if s["type"] != "power_cycle"], ctx)
    steps = [c for c in pi.esptool() if c[-1] != "flash_id"]  # drop the JTAG probe
    flags = [(c[c.index("--before") + 1], c[c.index("--after") + 1]) for c in steps]
    assert [c[-1] if c[-1] == "erase_flash" else c[-3] for c in steps] == [
        "erase_flash", "write_flash", "verify_flash"
    ]
    assert flags == [
        ("no_reset", "no_reset"),
        ("no_reset", "no_reset"),
        ("no_reset", "watchdog_reset"),  # the ONE watchdog reset is the last command
    ]


async def test_s2_blank_board_fails_clearly_and_is_not_a_host_wedge() -> None:
    pi = BenchPi(None)
    ctx = _ctx(pi, METRO)
    with pytest.raises(StageError, match="needs manual BOOT\\+RESET") as info:
        await run_stages([{"type": "enter_bootloader", "entry": "native_usb"}], ctx)
    assert not isinstance(info.value, HostUsbWedgedError)
    assert pi.esptool() == []
    assert not any("solenoid" in " ".join(c) for c in pi.calls)


async def test_s2_recovery_never_issues_default_reset() -> None:
    pi = BenchPi(None)
    ctx = _ctx(pi, METRO)
    with pytest.raises(StageError, match="BOOT\\+RESET"):
        await _recover_download_via_hub({}, ctx, reason="flash write wedged")
    assert not any("default_reset" in c or "default-reset" in c for c in sum(pi.calls, []))


async def test_s2_probe_ladder_is_rom_only_without_busid() -> None:
    dev = {k: v for k, v in METRO.items() if k != "hub_port_path"}
    pi = BenchPi(ROM_OTG)
    ctx = _ctx(pi, dev)
    await run_stages([{"type": "enter_bootloader"}], ctx)
    probe = pi.esptool()[0]
    assert "--no-stub" in probe and probe[-1] == "flash_id"


# --------------------------------------------------------------------------- #
# esptool spelling
# --------------------------------------------------------------------------- #


def test_esptool_cli_style() -> None:
    assert esptool_cli_style("esptool v5.7.0\n5.7.0") == "v5"
    assert esptool_cli_style("esptool.py v4.8.1") == "legacy"
    assert esptool_cli_style("") == "legacy"
    argv = ["python3", "-m", "esptool", "--before", "no_reset", "--after", "watchdog_reset",
            "write_flash", "--erase-all", "0x0", "fw.bin"]
    assert spell_esptool_argv(argv, "v5")[3:8] == [
        "--before", "no-reset", "--after", "watchdog-reset", "write-flash"
    ]
    assert spell_esptool_argv(argv, "legacy") == argv


async def test_auto_spelling_probes_the_version_once_per_job() -> None:
    pi = BenchPi(ROM_OTG)
    cache: dict[str, str] = {}
    for _ in range(2):
        f = EsptoolFlasher(transport=pi, port=BY_PATH, cli="auto", cli_cache=cache)
        await f.erase(before="no_reset", after="no_reset")
    versions = [c for c in pi.calls if c[1:4] == ["-m", "esptool", "version"]]
    assert len(versions) == 1 and cache == {"style": "v5", "version": (5, 7)}
    assert all("erase-flash" in c for c in pi.esptool())


# --------------------------------------------------------------------------- #
# host-local flashing (arduino-ws jobs): esptool on the Pi, not over USB/IP
# --------------------------------------------------------------------------- #


def _arduino(
    controller: Any, dut: Any, device: dict[str, Any], **plan: Any
) -> ArduinoWsExecAdapter:
    return ArduinoWsExecAdapter(
        controller_transport=controller,
        dut_transport=dut,
        job_id="job-1",
        source={"repo": "https://example.invalid/ws.git", "ref": "main", "setup": ["true"]},
        params={},
        exec_plan={"build_host": "controller", "pio_env": "metro_s2", **plan},
        device=device,
        server_addr="192.168.1.180",
        work_dir=PurePosixPath("/tmp/hil/job-1"),
    )


def test_flash_mode_selection_native_usb_goes_host_local() -> None:
    c, d = AsyncMock(), AsyncMock()
    assert _arduino(c, d, METRO).effective_flash_mode() == "host-local"
    assert _arduino(c, d, METRO, flash_mode="usbip").effective_flash_mode() == "host-local"
    # fallback: explicit opt-in keeps USB/IP; non-native boards keep the plan's mode
    assert (
        _arduino(c, d, METRO, native_usb_usbip=True).effective_flash_mode() == "usbip"
    )
    huzzah = {"id": "mcu-huzzah32", "model": "Feather HUZZAH32", "hub_port_path": "1-1.3"}
    assert _arduino(c, d, huzzah).effective_flash_mode() == "usbip"


async def test_host_local_flash_runs_on_the_pi_with_s2_layout() -> None:
    controller = AsyncMock()
    controller.exec = AsyncMock(return_value=_r(0))
    controller.copy_from = AsyncMock(return_value=None)
    pi = BenchPi(APP, after_touch=ROM_OTG)
    adapter = _arduino(controller, pi, METRO)
    await adapter._flash()
    # never attached over USB/IP, never flashed from the controller
    assert not any("usbip" in " ".join(c.args[0]) for c in controller.exec.call_args_list)
    assert not any("usbip" in " ".join(c) for c in pi.calls)
    # ONE write and no separate identity read on the USB-OTG ROM: the record's
    # MAC is checked in the write session's own connect output.
    assert pi.reads() == []
    writes = pi.esptool()
    assert len(writes) == 1
    argv = writes[0]
    assert argv[argv.index("--baud") + 1] == "921600"
    assert pi.sessions() == [argv]
    assert "BOARD_IDENTITY verdict=match" in adapter._deploy_stdout
    assert argv[argv.index("--chip") + 1] == "esp32s2"
    assert argv[argv.index("--before") + 1] == "no-reset"
    assert argv[argv.index("--after") + 1] == "watchdog-reset"
    tail = argv[argv.index("write-flash") + 1:]
    assert tail[:2] == ["0x1000", "/tmp/hil/job-1-fw/bootloader.bin"]  # S2 bootloader offset
    assert ["stty", "-F", BY_PATH, "1200"] in pi.calls


async def test_host_local_flash_blank_board_reports_boot_reset() -> None:
    controller = AsyncMock()
    controller.copy_from = AsyncMock(return_value=None)
    pi = BenchPi(None)
    with pytest.raises(RuntimeError, match="needs manual BOOT\\+RESET"):
        await _arduino(controller, pi, METRO)._flash()
    assert pi.esptool() == []


# --------------------------------------------------------------------------- #
# review follow-ups (2026-12-09): S2 erase folding, tighter guard, grace window
# --------------------------------------------------------------------------- #

#: The CI caller's explicit stages (examples/wippersnapper-arduino/hil-checkin-run.sh).
CHECKIN_STAGES = [
    {"type": "enter_bootloader"},
    {"type": "erase", "before": "no_reset", "after": "no_reset"},
    {"type": "flash", "offset": "0x0", "before": "no_reset", "after": "no_reset"},
    {"type": "power_cycle"},
    {"type": "write_secrets_msc"},
    {"type": "power_cycle"},
    {"type": "verify_checkin"},
]


def _caller_stage_lists() -> dict[str, list[dict[str, Any]]]:
    import importlib.util
    import json
    import sys

    spec = importlib.util.spec_from_file_location(
        "ws_v2_suite", Path("examples/io-staging-ws-v2/ws_v2_suite.py")
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules.setdefault("ws_v2_suite", mod)  # dataclasses need the module registered
    spec.loader.exec_module(mod)
    from hil_controller import bisect
    from hil_controller.web.router import _firmware_bench_stages_from_form

    form = {k: "on" for k in ("stage_enter_bootloader", "stage_erase", "stage_flash",
                              "stage_verify", "stage_power_boot", "stage_secrets",
                              "stage_power_final")}
    lists = {
        "checkin": CHECKIN_STAGES,
        "ws_v2": list(mod._ESP32_FLASH_STAGES),
        "bisect-esptool": bisect.default_stages("esptool"),
        "web-form": _firmware_bench_stages_from_form(form),
    }
    for name in ("pr1014-i2c.json", "pr1014-i2c-modify.json"):
        lists[name] = json.loads(Path("examples/mcp", name).read_text())["params"]["stages"]
    return lists


CALLERS = [
    "checkin", "ws_v2", "pr1014-i2c.json", "pr1014-i2c-modify.json", "bisect-esptool", "web-form"
]


def test_checkin_script_still_sends_the_explicit_erase() -> None:
    text = Path("examples/wippersnapper-arduino/hil-checkin-run.sh").read_text(encoding="utf-8")
    assert '{type:"erase",  before:"no_reset", after:"no_reset"}' in text


@pytest.mark.parametrize("name", CALLERS)
def test_caller_pipelines_fold_into_one_session_on_s2(name) -> None:
    stages, notes = enu.fold_s2_erase_into_flash(_caller_stage_lists()[name], "esp32s2")
    types = [s["type"] for s in stages]
    assert "erase" not in types and "verify" not in types
    flash = next(s for s in stages if s["type"] == "flash")
    assert flash["erase_all"] is True
    assert (flash["before"], flash["after"]) == ("no_reset", "watchdog_reset")
    assert notes
    enu.check_no_reset_after_erase(stages, "esp32s2")  # the guard accepts the result


@pytest.mark.parametrize("name", CALLERS)
@pytest.mark.parametrize("family", ["esp32s3", None])
def test_caller_pipelines_unchanged_and_allowed_elsewhere(name, family) -> None:
    original = _caller_stage_lists()[name]
    stages, notes = enu.fold_s2_erase_into_flash(original, family)
    assert stages == original and notes == []
    enu.check_no_reset_after_erase(stages, family)  # no existing S3 caller is refused


def test_s2_erase_without_a_following_flash_is_refused() -> None:
    with pytest.raises(ValueError, match="not a flash"):
        enu.fold_s2_erase_into_flash(
            [{"type": "erase", "before": "no_reset", "after": "no_reset"}, {"type": "power_cycle"}],
            "esp32s2",
        )
    with pytest.raises(ValueError, match="verify, not a flash"):
        enu.fold_s2_erase_into_flash(
            [{"type": "erase"}, {"type": "verify"}, {"type": "flash"}], "esp32s2"
        )


def test_guard_treats_omitted_before_as_reset_and_refuses_explicit_reset_after_erase() -> None:
    with pytest.raises(ValueError, match="default_reset \\(omitted\\)"):
        enu.check_no_reset_after_erase(
            [{"type": "erase", "after": "no_reset"}, {"type": "flash"}], "esp32s3"
        )
    # an omitted `after` on an erase is esptool's own default: allowed (rescue routes)
    enu.check_no_reset_after_erase([{"type": "erase", "before": "no_reset"}], "esp32s3")
    enu.check_no_reset_after_erase([{"type": "esptool_rescue", "action": "erase_flash"}], "esp32s2")
    for after in ("hard_reset", "watchdog_reset", "soft_reset", "hard-reset"):
        with pytest.raises(ValueError, match="reboots the blank chip"):
            enu.check_no_reset_after_erase([{"type": "erase", "after": after}], "esp32s3")
    with pytest.raises(ValueError):
        enu.check_no_reset_after_erase(
            [{"type": "esptool_rescue", "action": "erase_flash", "after": "no_reset"},
             {"type": "esptool_rescue", "action": "write_flash"}],
            "esp32s2",
        )
    # the write session itself may end in the reset that boots the new firmware
    enu.check_no_reset_after_erase(
        [{"type": "flash", "erase_all": True, "before": "no_reset", "after": "watchdog_reset"}],
        "esp32s2",
    )


async def test_s2_checkin_pipeline_runs_as_one_esptool_session() -> None:
    pi = BenchPi(APP, after_touch=ROM_OTG)
    ctx = _ctx(pi, METRO, esptool_cli="legacy")
    stages, _ = enu.fold_s2_erase_into_flash(CHECKIN_STAGES[:3], "esp32s2")
    await run_stages(stages, ctx)
    esptool = pi.esptool()
    assert len(esptool) == 1, esptool
    assert "erase_flash" not in esptool[0] and "--erase-all" in esptool[0]
    assert ctx.dut_disturbed == "erase"  # a board lost after --erase-all is an erase


async def test_absent_on_first_look_waits_before_calling_it_blank() -> None:
    """Right after a power-cycle (or mid app reboot) nothing is enumerated for a
    moment: the entry polls instead of reporting a blank board."""
    pi = BenchPi(None)
    looks = {"n": 0}
    real = pi._exec

    async def exec_(argv: list[str], **kw: Any) -> MagicMock:
        if "idVendor" in " ".join(argv):
            looks["n"] += 1
            if looks["n"] == 6:
                pi.state = ROM_OTG
        return await real(argv, **kw)

    pi.exec = AsyncMock(side_effect=exec_)
    mode, _ = await enu.enter_rom_download(
        pi, port=BY_PATH, busid=BUSID, touch=await _touch_into(pi)
    )
    assert mode.kind == enu.ROM and looks["n"] >= 6


async def test_blank_after_the_grace_window_is_dut_lost() -> None:
    pi = BenchPi(None)
    ctx = _ctx(pi, METRO)
    with pytest.raises(DutLostError, match="needs manual BOOT\\+RESET") as info:
        await run_stages([{"type": "enter_bootloader", "entry": "native_usb"}], ctx)
    assert not isinstance(info.value, HostUsbWedgedError)
    polls = [c for c in pi.calls if "idVendor" in " ".join(c)]
    assert len(polls) > 20  # ~15 s of 0.5 s polls before giving up


@pytest.mark.parametrize(
    ("device", "family"),
    [
        ({"id": "usbip-bridge-esp32-s31"}, None),
        ({"model": "anything"}, None),
        ({"build_target": "esp32s31"}, None),
        ({"model": "ESP32-S3 DevKitC"}, "esp32s3"),
        ({"build_target": "esp32s3_n16r8"}, "esp32s3"),
    ],
)
def test_family_does_not_match_s31(device, family) -> None:
    assert enu.native_usb_family(device) == family
    assert enu.native_usb_family({}, "esp32s31") is None


def test_boot_strap_never_cycles_a_hub_feed() -> None:
    from hil_controller.adapters.bench_stages import _boot_strap

    pi = BenchPi(None)
    dev = {**METRO, "bootsel_channel": 10}
    ctx = _ctx(pi, dev, hub_feed_channels=frozenset({0}))
    assert _boot_strap({}, ctx) is not None  # ch2 is the Metro's own channel
    assert _boot_strap({"solenoid_channel": 0}, ctx) is None  # stage override onto a feed
    ctx_feed = _ctx(pi, {**dev, "solenoid_channel": 0}, hub_feed_channels=frozenset({0}))
    assert _boot_strap({}, ctx_feed) is None


async def test_boot_strap_adapter_carries_the_feeds() -> None:
    from hil_controller.adapters.bench_stages import _boot_strap

    pi = BenchPi(None)
    ctx = _ctx(pi, {**METRO, "bootsel_channel": 10}, hub_feed_channels=frozenset({0}))
    strap = _boot_strap({}, ctx)
    assert strap is not None
    await strap()
    cli = [c for c in pi.calls if "solenoid_hub_cli" in " ".join(c)]
    assert cli and not any(c[-1] == "0" or "0" == c[3:4][0] for c in cli if len(c) > 3)


async def test_bridge_dut_skips_the_native_sysfs_entry() -> None:
    pi = BenchPi(ROM_OTG)
    ctx = _ctx(pi, METRO, usb_on_dut_host=False)
    await run_stages([{"type": "enter_bootloader"}], ctx)
    assert not any("idVendor" in " ".join(c) for c in pi.calls)  # no local sysfs read
    assert pi.esptool()  # the esptool ladder ran instead


def test_arduino_exec_s3_stays_on_pio_unless_opted_in() -> None:
    c, d = AsyncMock(), AsyncMock()
    s3 = {"id": "revtft", "model": "Feather ESP32-S3 Reverse TFT", "hub_port_path": "1-1.1.1.2"}
    assert _arduino(c, d, s3).effective_flash_mode() == "usbip"
    assert _arduino(c, d, s3, native_usb_host_local=True).effective_flash_mode() == "host-local"


def test_arduino_exec_s2_falls_back_without_busid_or_shell() -> None:
    from hil_controller.hosts.esp_bridge import EspUsbipBridgeClient

    c, d = AsyncMock(), AsyncMock()
    no_busid = {k: v for k, v in METRO.items() if k != "hub_port_path"}
    assert _arduino(c, d, no_busid).effective_flash_mode() == "usbip"
    bridge = MagicMock()
    bridge.bridge = MagicMock(spec=EspUsbipBridgeClient)
    assert _arduino(c, bridge, METRO).effective_flash_mode() == "usbip"


# --------------------------------------------------------------------------- #
# A-36 (#47 review low 9): --after watchdog_reset needs esptool >= 4.8
# --------------------------------------------------------------------------- #
def test_esptool_version_parsing() -> None:
    from hil_controller.adapters.flashers.esptool import esptool_version

    assert esptool_version("esptool v5.7.0\n5.7.0") == (5, 7)
    assert esptool_version("esptool.py v4.8.1") == (4, 8)
    assert esptool_version("esptool.py v4.7.0") == (4, 7)
    assert esptool_version("command not found") is None
    # review: a warning line ahead of the banner is not the esptool version
    assert esptool_version("Python 3.11 is deprecated\nesptool.py v4.8.1\n4.8.1") == (4, 8)
    assert esptool_version("WARNING: Python 3.9.2\n5.1.0") == (5, 1)
    assert esptool_version("Python 3.11.2") is None


@pytest.mark.parametrize(
    ("version", "refused"),
    [("esptool.py v4.7.0", True), ("esptool.py v4.8.1", False), ("esptool v5.1.0", False)],
)
async def test_watchdog_reset_needs_esptool_4_8(version: str, refused: bool) -> None:
    from hil_controller.adapters.flashers.base import FlasherError

    pi = BenchPi(ROM_OTG, esptool_version=version)
    f = EsptoolFlasher(transport=pi, port=BY_PATH, cli="auto", cli_cache={})
    if refused:
        with pytest.raises(FlasherError, match=r"watchdog_reset needs esptool >= 4\.8 .*4\.7"):
            await f.erase(before="no_reset", after="watchdog_reset")
        assert pi.esptool() == []  # refused before any esptool session
    else:
        await f.erase(before="no_reset", after="watchdog_reset")
        assert len(pi.esptool()) == 1


async def test_watchdog_reset_unchecked_with_a_fixed_spelling() -> None:
    pi = BenchPi(ROM_OTG, esptool_version="esptool.py v4.7.0")
    f = EsptoolFlasher(transport=pi, port=BY_PATH, cli="legacy", cli_cache={})
    await f.erase(before="no_reset", after="watchdog_reset")
    assert not [c for c in pi.calls if c[1:4] == ["-m", "esptool", "version"]]



async def test_watchdog_reset_refused_before_any_board_session() -> None:
    """A-36 review: the refusal happens in run_stages' preflight, before
    enter_bootloader or the erase touch the board (no esptool session, no
    1200-baud touch), with one ``esptool version`` call for the whole job."""
    from hil_controller.adapters.bench_stages import StageError

    pi = BenchPi(ROM_OTG, esptool_version="esptool.py v4.7.0\n4.7.0")
    ctx = _ctx(pi, METRO, esptool_cli="auto")
    stages = [s for s in default_stages_for(METRO) if s["type"] != "power_cycle"]
    assert any(s.get("after") == "watchdog_reset" for s in stages)
    with pytest.raises(StageError, match=r"preflight: .*watchdog_reset needs esptool >= 4\.8"):
        await run_stages(stages, ctx)
    versions = [c for c in pi.calls if c[1:4] == ["-m", "esptool", "version"]]
    assert len(versions) == 1
    assert [c for c in pi.calls if c not in versions] == []  # nothing else ran
