"""Firmware-bench board-identity check and LittleFS secrets stages, with a fake esptool."""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from hil_controller.adapters.bench_stages import (
    DEFAULT_FLASH_STAGES,
    BenchContext,
    BoardIdentityError,
    StageError,
    WrongBoardError,
    run_stages,
)
from hil_controller.adapters.flashers.base import Artifact
from hil_controller.adapters.littlefs_secrets import read_littlefs_image
from hil_controller.hosts.base import ExecResult

PORT = "/dev/serial/by-path/platform-xhci-hcd.0-usb-0:1.3:1.0-port0"
ESP32_READ_MAC = """esptool.py v4.7.0
Chip is ESP32-D0WD-V3 (revision v3.1)
MAC: cc:db:a7:0c:73:a0
"""
C6_V5_READ_MAC = """Connected to ESP32-C6 on /dev/ttyACM0:
Chip type:          ESP32-C6 (QFN40) (revision v0.1)
BASE MAC:           40:4c:ca:5a:75:04
MAC_EXT:            ff:fe
MAC:                40:4c:ca:ff:fe:5a:75:04
"""
SECRETS = {
    "IO_USERNAME": "benchuser",
    "IO_KEY": "aio_ExampleKey0000EXMP",
    "WIFI_SSID": "bench-wifi",
    "WIFI_PASSWORD": "changeme",
}


def _result(exit_status: int = 0, stdout: str = "", stderr: str = "") -> MagicMock:
    r = MagicMock(spec=ExecResult)
    r.exit_status, r.stdout, r.stderr = exit_status, stdout, stderr
    return r


class FakeHost:
    """A DUT host whose esptool answers read_mac with *mac_text*; records everything."""

    def __init__(self, mac_text: str = ESP32_READ_MAC, mac_rc: int = 0) -> None:
        self.mac_text = mac_text
        self.mac_rc = mac_rc
        self.argvs: list[list[str]] = []
        self.copied: dict[str, bytes] = {}
        self.copy_to = AsyncMock(side_effect=self._copy)

    async def exec(self, argv: list[str], **_kw: Any) -> MagicMock:
        self.argvs.append(list(argv))
        if "read_mac" in argv:
            return _result(self.mac_rc, stdout=self.mac_text)
        return _result(0, stdout="Wrote 1000 bytes at 0x00000000 in 1.0 seconds")

    async def _copy(self, local: Path, remote: Any) -> None:
        self.copied[str(remote)] = Path(local).read_bytes()

    def esptool(self) -> list[list[str]]:
        return [a for a in self.argvs if "esptool" in a]

    def writes(self) -> list[list[str]]:
        return [
            a for a in self.esptool()
            if any(c in a for c in ("write_flash", "erase_flash", "write-flash", "erase-flash"))
        ]


def _ctx(host: FakeHost, hub: AsyncMock, tmp_path: Path, **kw: Any) -> BenchContext:
    kw.setdefault("artifact", Artifact(path="/tmp/hil/job/firmware.bin", kind="bin", offset=0))
    # Explicit enforce: these tests also cover records with no MAC (where the
    # production default, auto, would skip the read).
    kw.setdefault("verify_identity", "enforce")
    return BenchContext(
        dut_transport=host,
        hub_transport=hub,
        flash_serial_port=PORT,
        esptool_chip="auto",
        identity_path=str(tmp_path / "identity.json"),
        littlefs_secrets_path=str(tmp_path / "littlefs-secrets.json"),
        secrets=dict(SECRETS),
        **kw,
    )


ERASE_FLASH = [
    {"type": "erase", "before": "no_reset", "after": "no_reset"},
    {"type": "flash", "offset": "0x0", "before": "no_reset", "after": "no_reset"},
]


async def test_wrong_board_aborts_before_any_write_and_touches_no_power(tmp_path):
    host, hub = FakeHost(ESP32_READ_MAC), AsyncMock()
    ctx = _ctx(host, hub, tmp_path, device={"id": "huzzah", "mac": "10:06:1C:18:CD:74"})
    with pytest.raises(WrongBoardError) as err:
        await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    assert str(err.value).startswith(
        f"wrong board at {PORT}: expected 10:06:1c:18:cd:74, saw cc:db:a7:0c:73:a0"
    )
    assert host.writes() == []
    assert len(host.esptool()) == 1
    assert hub.exec.call_count == 0  # no power-cycle / recovery
    doc = json.loads((tmp_path / "identity.json").read_text())
    assert doc["verdict"] == "mismatch" and doc["observed"]["mac"] == "cc:db:a7:0c:73:a0"


async def test_matching_board_reads_once_then_writes(tmp_path):
    host, hub = FakeHost(ESP32_READ_MAC), AsyncMock()
    ctx = _ctx(
        host, hub, tmp_path, device={"id": "huzzah", "mac": "CC-DB-A7-0C-73-A0", "chip": "ESP32"}
    )
    await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    esptool = host.esptool()
    assert len(esptool) == 3
    read = esptool[0]
    # ROM-only read that keeps the chip in download mode for the erase.
    assert "--no-stub" in read and read[-1] == "read_mac"
    assert read[read.index("--before") + 1] == "no_reset"
    assert read[read.index("--after") + 1] == "no_reset"
    assert "erase_flash" in esptool[1] and "write_flash" in esptool[2]
    assert json.loads((tmp_path / "identity.json").read_text())["verdict"] == "match"


async def test_chip_mismatch_is_a_wrong_board(tmp_path):
    host = FakeHost(C6_V5_READ_MAC)
    ctx = _ctx(host, AsyncMock(), tmp_path, device={"id": "c5", "chip": "esp32c5"})
    with pytest.raises(WrongBoardError, match="expected chip esp32c5, saw esp32c6"):
        await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    assert host.writes() == []


async def test_unrecorded_mac_logs_and_continues_with_asset(tmp_path):
    host = FakeHost(C6_V5_READ_MAC)
    lines: list[str] = []
    ctx = _ctx(host, AsyncMock(), tmp_path, device={"id": "c6"}, emit=lines.append)
    await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    assert len(host.writes()) == 2
    doc = json.loads((tmp_path / "identity.json").read_text())
    assert doc["verdict"] == "unrecorded"
    assert doc["record_with"] == {
        "method": "PATCH", "path": "/v1/devices/c6",
        "json": {"mac": "40:4c:ca:5a:75:04", "chip": "esp32c6"},
    }
    assert any("PATCH /v1/devices/c6" in ln for ln in lines)


async def test_unreadable_fails_closed_when_record_has_mac(tmp_path):
    host = FakeHost("A fatal error occurred: Failed to connect", mac_rc=2)
    ctx = _ctx(host, AsyncMock(), tmp_path, device={"id": "huzzah", "mac": "cc:db:a7:0c:73:a0"})
    orig = ctx.make_flasher

    def make(which: str) -> Any:
        f = orig(which)
        f.connect_retries = 0
        return f

    ctx.make_flasher = make  # type: ignore[method-assign]
    with pytest.raises(BoardIdentityError, match="record expects cc:db:a7:0c:73:a0"):
        await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    assert host.writes() == []


async def test_unreadable_without_record_continues(tmp_path):
    host = FakeHost("A fatal error occurred", mac_rc=2)
    ctx = _ctx(host, AsyncMock(), tmp_path, device={"id": "huzzah"})
    orig = ctx.make_flasher

    def make(which: str) -> Any:
        f = orig(which)
        f.connect_retries = 0
        return f

    ctx.make_flasher = make  # type: ignore[method-assign]
    await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    assert len(host.writes()) == 2


async def test_identity_skipped_for_non_esptool_flashers(tmp_path):
    host = FakeHost()
    ctx = _ctx(host, AsyncMock(), tmp_path, device={"id": "pico", "mac": "aa:bb:cc:dd:ee:ff"})
    await run_stages(
        [{"type": "flash", "flasher": "bossac", "offset": "0x4000", "min_retry_s": 0}], ctx
    )
    assert not [a for a in host.argvs if "read_mac" in a]


async def test_default_esp32_cycle_checks_identity_before_erase(tmp_path):
    host = FakeHost(ESP32_READ_MAC)
    ctx = _ctx(host, AsyncMock(), tmp_path, device={"id": "huzzah", "mac": "cc:db:a7:0c:73:a0"})
    stages = [dict(s) for s in DEFAULT_FLASH_STAGES if s["type"] in ("erase", "flash", "verify")]
    await run_stages(stages, ctx)
    cmds = [a[-1] if "read_mac" in a else a[a.index("--after") + 2] for a in host.esptool()]
    assert cmds[0] == "read_mac" and cmds[1] == "erase_flash"


async def test_observe_logs_a_mismatch_and_writes_anyway(tmp_path):
    host = FakeHost(ESP32_READ_MAC)
    lines: list[str] = []
    ctx = _ctx(
        host, AsyncMock(), tmp_path, device={"id": "huzzah", "mac": "10:06:1c:18:cd:74"},
        verify_identity="observe", emit=lines.append,
    )
    await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    assert len(host.writes()) == 2
    doc = json.loads((tmp_path / "identity.json").read_text())
    assert doc["verdict"] == "mismatch" and doc["mode"] == "observe"
    assert any("WARNING: wrong board" in ln and "observe" in ln for ln in lines)


async def test_observe_reads_a_board_with_no_mac_on_record(tmp_path):
    host = FakeHost(C6_V5_READ_MAC)
    ctx = _ctx(host, AsyncMock(), tmp_path, device={"id": "c6"}, verify_identity="observe")
    await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    assert len([a for a in host.esptool() if "read_mac" in a]) == 1
    assert json.loads((tmp_path / "identity.json").read_text())["verdict"] == "unrecorded"
    assert ctx.dut_mac == "40:4c:ca:5a:75:04"  # handed on to verify_checkin


async def test_auto_without_a_recorded_mac_runs_no_esptool_read(tmp_path):
    host = FakeHost(ESP32_READ_MAC)
    ctx = _ctx(host, AsyncMock(), tmp_path, device={"id": "huzzah"}, verify_identity="auto")
    await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    assert not [a for a in host.argvs if "read_mac" in a]
    assert len(host.writes()) == 2
    assert not (tmp_path / "identity.json").exists()


async def test_auto_with_a_recorded_mac_enforces(tmp_path):
    host = FakeHost(ESP32_READ_MAC)
    ctx = _ctx(
        host, AsyncMock(), tmp_path, device={"id": "huzzah", "mac": "10:06:1c:18:cd:74"},
        verify_identity="auto",
    )
    with pytest.raises(WrongBoardError):
        await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    assert host.writes() == []


async def test_invalid_recorded_mac_is_a_clear_infra_error(tmp_path):
    host = FakeHost(ESP32_READ_MAC)
    ctx = _ctx(host, AsyncMock(), tmp_path, device={"id": "huzzah", "mac": "not-a-mac"})
    with pytest.raises(BoardIdentityError, match="recorded mac 'not-a-mac' is not a MAC"):
        await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    assert host.esptool() == []  # refused before any esptool session
    # observe: warned, then read and written as if unrecorded
    host = FakeHost(ESP32_READ_MAC)
    ctx = _ctx(
        host, AsyncMock(), tmp_path, device={"id": "huzzah", "mac": "not-a-mac"},
        verify_identity="observe",
    )
    await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    assert len(host.writes()) == 2


# --------------------------------------------------------------------------- #
# LittleFS secrets                                                            #
# --------------------------------------------------------------------------- #


def _table(fs_offset: int, fs_size: int) -> bytes:
    def e(t: int, st: int, off: int, size: int, label: str) -> bytes:
        return struct.pack("<2sBBII16sI", b"\xaa\x50", t, st, off, size, label.encode(), 0)

    return (
        e(1, 2, 0x9000, 0x5000, "nvs") + e(0, 0x10, 0x10000, 0x140000, "app0")
        + e(1, 0x82, fs_offset, fs_size, "spiffs") + b"\xff" * 32
    )


def _firmware(tmp_path: Path, fs_offset: int = 0x3D0000, fs_size: int = 0x20000) -> Path:
    data = bytearray(b"\xff" * 0x10000)
    table = _table(fs_offset, fs_size)
    data[0x8000 : 0x8000 + len(table)] = table
    data += b"\xa5" * 0x1000
    path = tmp_path / "fw.combined.bin"
    path.write_bytes(bytes(data))
    return path


def _secret_values() -> list[str]:
    return [SECRETS["IO_KEY"], SECRETS["WIFI_PASSWORD"]]


async def test_flash_merges_littlefs_secrets_into_one_write(tmp_path):
    host, hub = FakeHost(ESP32_READ_MAC), AsyncMock()
    fw = _firmware(tmp_path)
    ctx = _ctx(
        host, hub, tmp_path, device={"id": "huzzah", "model": "Huzzah32"},
        local_firmware_path=str(fw), protomq_host="192.168.1.10", protomq_port=1884,
    )
    stages = [
        {"type": "flash", "offset": "0x0", "before": "no_reset", "after": "no_reset",
         "littlefs_secrets": True},
        {"type": "verify", "before": "no_reset", "after": "no_reset"},
    ]
    await run_stages(stages, ctx)
    writes = host.writes()
    assert len(writes) == 1  # firmware + secrets in ONE write_flash
    argv = writes[0]
    tail = argv[argv.index("write_flash") + 1 :]
    # M5: two segments, the job's own firmware untouched, no 0xFF padding
    assert tail[:2] == ["0x0", "/tmp/hil/job/firmware.bin"]
    assert tail[2] == "0x3D0000" and tail[3].endswith("littlefs-secrets.bin")
    remote = tail[3]
    image = host.copied[remote]
    assert len(image) == 0x20000  # just the partition, nothing padded
    assert list(host.copied) == [remote]  # only the secrets image was uploaded
    files = read_littlefs_image(image)
    doc = json.loads(files["secrets.json"])
    assert doc["io_key"] == SECRETS["IO_KEY"] and doc["io_port"] == 1884
    assert doc["network_type_wifi"]["network_password"] == "changeme"
    # verify checks the firmware itself; the secrets file is removed afterwards
    verify = [a for a in host.esptool() if "verify_flash" in a][0]
    assert verify[-1] == "/tmp/hil/job/firmware.bin"
    assert ctx.artifact is not None and ctx.artifact.path == "/tmp/hil/job/firmware.bin"
    rm = [a for a in host.argvs if a[:2] == ["rm", "-rf"]]
    assert rm and remote.startswith(rm[-1][2])
    assert ctx.secret_files == []
    # Nothing secret in the transcript; the asset is masked.
    flat = json.dumps(ctx.transcript)
    assert not any(v in flat for v in _secret_values())
    asset = (tmp_path / "littlefs-secrets.json").read_text()
    assert not any(v in asset for v in _secret_values())
    assert json.loads(asset)["partition"]["offset"] == "0x3D0000"


async def test_flash_littlefs_refuses_a_firmware_reaching_into_the_filesystem(tmp_path):
    host = FakeHost(ESP32_READ_MAC)
    fw = tmp_path / "filled.bin"
    data = bytearray(_firmware(tmp_path).read_bytes())
    data += bytes([0xFF]) * (0x3D0000 + 0x20000 - len(data))  # filled to flash size
    fw.write_bytes(bytes(data))
    ctx = _ctx(
        host, AsyncMock(), tmp_path, device={"id": "huzzah", "model": "Huzzah32"},
        local_firmware_path=str(fw), protomq_host="h", protomq_port=1,
    )
    with pytest.raises(StageError, match="reaches into the filesystem partition"):
        await run_stages([{"type": "flash", "offset": "0x0", "littlefs_secrets": True}], ctx)
    assert host.writes() == [] and host.copied == {}


async def test_flash_littlefs_without_local_firmware_uses_the_board_table(tmp_path):
    host = FakeHost(ESP32_READ_MAC)
    ctx = _ctx(
        host, AsyncMock(), tmp_path, device={"id": "v2", "model": "Feather ESP32 V2"},
        protomq_host="h", protomq_port=1,
    )
    await run_stages([{"type": "flash", "offset": "0x0", "littlefs_secrets": True}], ctx)
    tail = host.writes()[0][host.writes()[0].index("write_flash") + 1 :]
    assert tail[0::2] == ["0x0", "0x670000"]


async def test_write_secrets_littlefs_separate_write_at_partition_offset(tmp_path):
    host = FakeHost(ESP32_READ_MAC)
    ctx = _ctx(
        host, AsyncMock(), tmp_path,
        device={"id": "v2", "build_target": "feather_esp32_v2", "mac": "cc:db:a7:0c:73:a0"},
        protomq_host="192.168.1.10", protomq_port=1884,
    )
    await run_stages(
        [{"type": "write_secrets_littlefs", "before": "no_reset", "after": "no_reset"}], ctx
    )
    assert "read_mac" in host.esptool()[0]
    writes = host.writes()
    assert len(writes) == 1 and writes[0][-2] == "0x670000"
    image = host.copied[writes[0][-1]]
    assert len(image) == 1572864
    assert json.loads(read_littlefs_image(image)["secrets.json"])["io_username"] == "benchuser"
    assert ctx.secret_files == []
    assert any(a[:2] == ["rm", "-rf"] for a in host.argvs)


async def test_secrets_file_removed_even_when_write_fails(tmp_path):
    host = FakeHost(ESP32_READ_MAC)
    orig = host.exec

    async def failing(argv: list[str], **kw: Any) -> MagicMock:
        if "write_flash" in argv:
            host.argvs.append(list(argv))
            return _result(2, stdout="Chip is ESP32\nA fatal error occurred: write failed")
        return await orig(argv, **kw)

    host.exec = failing  # type: ignore[method-assign]
    ctx = _ctx(
        host, AsyncMock(), tmp_path, device={"id": "v2", "build_target": "feather_esp32_v2"},
        protomq_host="h", protomq_port=1,
    )
    with pytest.raises(Exception):
        await run_stages([{"type": "write_secrets_littlefs", "min_retry_s": 0}], ctx)
    assert ctx.secret_files == []
    assert any(a[:2] == ["rm", "-rf"] for a in host.argvs)


async def test_write_secrets_littlefs_refuses_native_s2(tmp_path):
    ctx = _ctx(
        FakeHost(), AsyncMock(), tmp_path, device={"id": "m", "model": "Metro ESP32-S2"},
        protomq_host="h", protomq_port=1,
    )
    with pytest.raises(StageError, match="littlefs_secrets: true on its flash stage"):
        await run_stages([{"type": "write_secrets_littlefs"}], ctx)


async def test_littlefs_needs_a_broker(tmp_path):
    ctx = _ctx(FakeHost(), AsyncMock(), tmp_path, device={"id": "v2", "model": "Feather ESP32 V2"})
    with pytest.raises(StageError, match="needs a broker host"):
        await run_stages([{"type": "write_secrets_littlefs"}], ctx)


async def test_littlefs_unknown_board_without_table(tmp_path):
    ctx = _ctx(
        FakeHost(), AsyncMock(), tmp_path, device={"id": "x", "model": "FireBeetle 2 ESP32-C5"},
        protomq_host="h", protomq_port=1,
    )
    with pytest.raises(StageError, match="no LittleFS partition"):
        await run_stages([{"type": "write_secrets_littlefs"}], ctx)


# --------------------------------------------------------------------------- #
# Native-USB ESP32-S2 (#47 cycle) and the arduino-ws host-local flash          #
# --------------------------------------------------------------------------- #

from tests.test_esp_native_usb import (  # noqa: E402
    APP,
    METRO,
    ROM_OTG,
    BenchPi,
    _arduino,
)
from tests.test_esp_native_usb import _ctx as _s2_ctx  # noqa: E402

S2_READ_MAC = (
    "Chip type:          ESP32-S2FNR2 (revision v0.0)\n"
    "MAC:                60:55:f9:da:ba:72\n"
)


class S2Pi(BenchPi):
    """The bench Pi from test_esp_native_usb, with esptool answering read-mac."""

    def __init__(self, *a: Any, mac_text: str = S2_READ_MAC, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.mac_text = mac_text

    async def _exec(self, argv: list[str], **kw: Any) -> MagicMock:
        if argv[1:3] == ["-m", "esptool"] and argv[-1] in ("read-mac", "read_mac"):
            self.calls.append(list(argv))
            return _result(0, stdout=self.mac_text)
        return await super()._exec(argv, **kw)


def _no_writes(pi: BenchPi) -> bool:
    return not any(a for a in pi.esptool() if any("write" in t or "erase" in t for t in a))


async def test_s2_identity_comes_from_the_one_merged_session(tmp_path, monkeypatch):
    """S2: touch entry, then ONE write-flash --erase-all of firmware + LittleFS
    secrets and no separate identity session: on the USB-OTG ROM a read-mac
    (even --no-stub, --after no_reset) dropped the Metro off USB (job 4d1ffabb).
    The MAC esptool prints when the write session connects is checked after it."""
    from hil_controller.adapters import esp_native_usb as enu

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(enu.asyncio, "sleep", _instant)
    fw = _firmware(tmp_path)
    pi = S2Pi(APP, after_touch=ROM_OTG)
    device = {**METRO, "mac": "60:55:F9:DA:BA:72", "chip": "esp32s2"}
    ctx = _s2_ctx(
        pi, device, esptool_cli="v5", local_firmware_path=str(fw),
        protomq_host="192.168.1.10", protomq_port=1884, secrets=dict(SECRETS),
        identity_path=str(tmp_path / "identity.json"), verify_identity="enforce",
    )
    stages = [
        {"type": "enter_bootloader", "entry": "native_usb"},
        {"type": "flash", "offset": "0x0", "erase_all": True, "before": "no_reset",
         "after": "watchdog_reset", "littlefs_secrets": True, "fs_offset": "0x3D0000",
         "fs_size": 0x20000},
    ]
    await run_stages(stages, ctx)
    esptool = pi.sessions()
    assert pi.reads() == []
    assert len(esptool) == 1 and "write-flash" in esptool[0]
    write = esptool[0]
    assert "--erase-all" in write
    tail = write[write.index("write-flash") + 2 :]
    assert tail[:3] == ["0x0", "/tmp/hil/j/firmware.bin", "0x3D0000"]
    assert tail[3].endswith("littlefs-secrets.bin")
    assert not any("default-reset" in " ".join(a) for a in esptool)
    assert ctx.rom_usb_otg
    doc = json.loads((tmp_path / "identity.json").read_text())
    assert doc["verdict"] == "match" and doc["stage"] == "flash"
    assert doc["observed"]["mac"] == "60:55:f9:da:ba:72"
    assert "connect output" in doc["method"]


async def test_s2_wrong_board_without_boot_out_fails_right_after_the_write(
    tmp_path, monkeypatch
):
    """No wipper_boot_out.txt MAC: the wrong board is caught from the write
    session's connect output, and the job stops there (no secrets, no check-in,
    no recovery power cycle)."""
    from hil_controller.adapters import esp_native_usb as enu

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(enu.asyncio, "sleep", _instant)
    pi = S2Pi(APP, after_touch=ROM_OTG)
    device = {**METRO, "mac": "84:f7:03:ef:bf:ba"}
    ctx = _s2_ctx(
        pi, device, esptool_cli="v5", identity_path=str(tmp_path / "identity.json"),
        verify_identity="enforce", protomq_host="h", protomq_port=1,
    )
    with pytest.raises(WrongBoardError, match="expected 84:f7:03:ef:bf:ba, saw 60:55:f9:da:ba:72"
                       ) as err:
        await run_stages(
            [
                {"type": "enter_bootloader", "entry": "native_usb"},
                {"type": "flash", "offset": "0x0", "erase_all": True, "before": "no_reset",
                 "after": "watchdog_reset"},
                {"type": "write_secrets_littlefs", "allow_separate_session": True},
            ],
            ctx,
        )
    assert "already wrote it" in str(err.value)
    assert pi.reads() == []
    assert len(pi.sessions()) == 1  # the flash; the secrets stage never ran
    assert not any("solenoid" in " ".join(c) for c in pi.calls)
    doc = json.loads((tmp_path / "identity.json").read_text())
    assert doc["verdict"] == "mismatch"


def _boot_out_reader(monkeypatch, text: str) -> list[str]:
    """Serve *text* as the DUT drive's wipper_boot_out.txt; returns the filters read."""
    import hil_controller.adapters.bench_stages as bs

    seen: list[str] = []

    async def fake_read(_transport: Any, *, msc_filter: str, globs: Any) -> dict[str, str]:
        seen.append(msc_filter)
        return {"/mnt/hil/WIPPER/wipper_boot_out.txt": text}

    monkeypatch.setattr(bs, "read_msc_files", fake_read)
    return seen


BOOT_OUT_METRO = (
    "Adafruit.io WipperSnapper\nFirmware Version: 2.0.0-alpha.1+8dcdba4d.831\n"
    "Board ID: metroesp32s2\nMAC Address: 60:55:F9:DA:BA:72\n"
)


async def test_s2_wrong_board_from_boot_out_stops_before_any_write(tmp_path, monkeypatch):
    """With an msc_filter, the running app's wipper_boot_out.txt is read before
    the touch: a MAC that is not the record's stops the job with nothing written."""
    from hil_controller.adapters import esp_native_usb as enu

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(enu.asyncio, "sleep", _instant)
    filters = _boot_out_reader(monkeypatch, BOOT_OUT_METRO)
    pi = S2Pi(APP, after_touch=ROM_OTG)
    ctx = _s2_ctx(
        pi, {**METRO, "mac": "84:f7:03:ef:bf:ba"}, esptool_cli="v5",
        identity_path=str(tmp_path / "identity.json"), verify_identity="enforce",
        msc_filter="usb-0:1.1.3:",
    )
    with pytest.raises(WrongBoardError, match="expected 84:f7:03:ef:bf:ba, saw 60:55:f9:da:ba:72"
                       ) as err:
        await run_stages(
            [
                {"type": "enter_bootloader", "entry": "native_usb"},
                {"type": "flash", "offset": "0x0", "erase_all": True, "before": "no_reset",
                 "after": "watchdog_reset"},
            ],
            ctx,
        )
    assert "Nothing was erased or written" in str(err.value)
    assert filters == ["usb-0:1.1.3:"]
    assert pi.sessions() == []
    doc = json.loads((tmp_path / "identity.json").read_text())
    assert doc["verdict"] == "mismatch" and doc["method"].startswith("wipper_boot_out.txt")


async def test_s2_matching_boot_out_then_one_session(tmp_path, monkeypatch):
    from hil_controller.adapters import esp_native_usb as enu

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(enu.asyncio, "sleep", _instant)
    _boot_out_reader(monkeypatch, BOOT_OUT_METRO)
    pi = S2Pi(APP, after_touch=ROM_OTG)
    ctx = _s2_ctx(
        pi, dict(METRO), esptool_cli="v5", identity_path=str(tmp_path / "identity.json"),
        msc_filter="usb-0:1.1.3:",
    )
    await run_stages(
        [
            {"type": "enter_bootloader", "entry": "native_usb"},
            {"type": "flash", "offset": "0x0", "erase_all": True, "before": "no_reset",
             "after": "watchdog_reset"},
        ],
        ctx,
    )
    assert pi.reads() == [] and len(pi.sessions()) == 1
    assert ctx.dut_board_id == "metroesp32s2"
    doc = json.loads((tmp_path / "identity.json").read_text())
    assert doc["verdict"] == "match" and doc["method"].startswith("wipper_boot_out.txt")


async def test_s2_explicit_erase_defers_to_its_own_session(tmp_path, monkeypatch):
    """An explicit erase (or esptool_rescue erase_flash) on an S2 gets no separate
    identity read either; its own connect output is checked."""
    from hil_controller.adapters import esp_native_usb as enu

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(enu.asyncio, "sleep", _instant)
    pi = S2Pi(ROM_OTG)
    ctx = _s2_ctx(
        pi, {**METRO, "mac": "84:f7:03:ef:bf:ba"}, esptool_cli="v5",
        identity_path=str(tmp_path / "identity.json"),
    )
    with pytest.raises(WrongBoardError):
        await run_stages(
            [{"type": "esptool_rescue", "action": "erase_flash", "enter_download": False,
              "before": "no_reset", "after": "no_reset"}],
            ctx,
        )
    assert pi.reads() == [] and len(pi.sessions()) == 1


async def test_arduino_host_local_checks_identity_from_the_write_session():
    controller = AsyncMock()
    controller.exec = AsyncMock(return_value=_result(0))
    controller.copy_from = AsyncMock(return_value=None)
    pi = S2Pi(APP, after_touch=ROM_OTG)
    with pytest.raises(RuntimeError, match="wrong board at .*expected 84:f7:03:ef:bf:ba") as err:
        await _arduino(controller, pi, {**METRO, "mac": "84:f7:03:ef:bf:ba"})._flash()
    assert "already wrote it" in str(err.value)
    assert pi.reads() == [] and len(pi.sessions()) == 1
    # Matching record: the single write, checked from its own output.
    pi = S2Pi(APP, after_touch=ROM_OTG)
    adapter = _arduino(controller, pi, {**METRO, "mac": "60:55:f9:da:ba:72"})
    await adapter._flash()
    assert pi.reads() == [] and len(pi.sessions()) == 1
    assert "BOARD_IDENTITY verdict=match" in adapter._deploy_stdout


async def test_arduino_host_local_honours_verify_identity_param():
    controller = AsyncMock()
    controller.exec = AsyncMock(return_value=_result(0))
    controller.copy_from = AsyncMock(return_value=None)
    # off: no check even though the record has a (wrong) MAC
    pi = S2Pi(APP, after_touch=ROM_OTG)
    adapter = _arduino(controller, pi, {**METRO, "mac": "84:f7:03:ef:bf:ba"})
    adapter.params = {"verify_identity": "off"}
    await adapter._flash()
    assert pi.reads() == [] and len(pi.esptool()) == 1
    assert "BOARD_IDENTITY" not in adapter._deploy_stdout
    # auto with no MAC on record: no check either
    pi = S2Pi(APP, after_touch=ROM_OTG)
    adapter = _arduino(controller, pi, {**METRO, "mac": None})
    await adapter._flash()
    assert pi.reads() == [] and "BOARD_IDENTITY" not in adapter._deploy_stdout
    # observe: a mismatch is noted, the job goes on
    pi = S2Pi(APP, after_touch=ROM_OTG)
    adapter = _arduino(controller, pi, {**METRO, "mac": "84:f7:03:ef:bf:ba"})
    adapter.params = {"verify_identity": "observe"}
    await adapter._flash()
    assert pi.reads() == [] and len(pi.esptool()) == 1
    assert "wrong board" in adapter._deploy_stdout


async def test_write_secrets_littlefs_releases_the_serial_capture(tmp_path):
    """After a power_cycle the capture holds the port: pause it around the
    identity read + write, resume for the boot log."""
    host = FakeHost(ESP32_READ_MAC)
    order: list[str] = []
    orig = host.exec

    async def exec_(argv: list[str], **kw: Any) -> MagicMock:
        if "esptool" in argv:
            order.append("read" if "read_mac" in argv else "write")
        return await orig(argv, **kw)

    host.exec = exec_  # type: ignore[method-assign]

    async def pause() -> None:
        order.append("pause")

    async def resume() -> None:
        order.append("resume")

    ctx = _ctx(
        host, AsyncMock(), tmp_path,
        device={"id": "huzzah", "model": "Huzzah32 ESP32 Feather v1", "mac": "cc:db:a7:0c:73:a0"},
        verify_identity="auto", protomq_host="h", protomq_port=1,
        pause_serial=pause, resume_serial=resume,
    )
    await run_stages([{"type": "write_secrets_littlefs"}], ctx)
    assert order == ["pause", "read", "write", "resume"]


async def test_uart_bridge_identity_read_uses_esptool_reset(tmp_path):
    """A UART-bridge board's identity read always resets into the ROM: after an
    earlier probe left the ROM at 921600, a 115200 no_reset read got "No serial
    data received" (job 62045d4b), which an enforced check would fail closed on."""
    host = FakeHost(ESP32_READ_MAC)
    ctx = _ctx(
        host, AsyncMock(), tmp_path,
        device={"id": "v2", "mac": "cc:db:a7:0c:73:a0", "usb": {"vid": "1a86", "pid": "55d4"}},
    )
    await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    read = host.esptool()[0]
    assert "read_mac" in read
    assert read[read.index("--before") + 1] == "default_reset"
    assert read[read.index("--after") + 1] == "no_reset"
    # The destructive stages get esptool's reset too on a UART bridge (infra 7).
    erase = host.writes()[0]
    assert erase[erase.index("--before") + 1] == "default_reset"


async def test_native_usb_identity_read_keeps_the_stage_before(tmp_path):
    host = FakeHost(ESP32_READ_MAC)
    ctx = _ctx(
        host, AsyncMock(), tmp_path,
        device={"id": "s3", "mac": "cc:db:a7:0c:73:a0", "usb": {"vid": "303a", "pid": "1001"}},
    )
    await run_stages([dict(s) for s in ERASE_FLASH], ctx)
    read = host.esptool()[0]
    assert read[read.index("--before") + 1] == "no_reset"


#: The head of a real S2 write session (job 896b4733, esptool v5.7.0): esptool
#: prints the chip and MAC when it connects, before it writes anything.
REAL_S2_WRITE_SESSION = """esptool v5.7.0
Serial port /dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.3:1.0:
NOTE: Pre-connection option "no-reset" was selected. Connection may fail if the chip is not in bootloader or flasher stub mode.
Connecting...
Detecting chip type... ESP32-S2
Connected to ESP32-S2 on /dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.3:1.0:
Chip type:          ESP32-S2 (revision v0.0)
Features:           Wi-Fi, Single Core, 240MHz, No Embedded Flash, No Embedded PSRAM, ADC and temperature sensor calibration in BLK2 of eFuse V2
Crystal frequency:  40MHz
USB mode:           USB-OTG
MAC:                60:55:f9:da:ba:72

Uploading stub flasher...
Running stub flasher...
Stub flasher running.
Changing baud rate to 921600...
Wrote 3124288 bytes (1165011 compressed) at 0x00000000 in 35.4 seconds (706.6 kbit/s).
Hash of data verified.
"""  # noqa: E501


def test_real_s2_write_session_names_the_board():
    from hil_controller.adapters.board_identity import compare_identity

    check = compare_identity(
        port="p", text=REAL_S2_WRITE_SESSION, expected_mac="60:55:F9:DA:BA:72",
        expected_chip="esp32s2",
    )
    assert check.verdict == "match"
    assert (check.observed_mac, check.observed_chip) == ("60:55:f9:da:ba:72", "esp32s2")


class FailingS2Pi(S2Pi):
    """An S2 whose write session fails before esptool sees the chip."""

    async def _exec(self, argv: list[str], **kw: Any) -> MagicMock:
        if argv[1:3] == ["-m", "esptool"] and "write-flash" in argv:
            self.calls.append(list(argv))
            return _result(2, stderr="A fatal error occurred: Could not open port")
        return await super()._exec(argv, **kw)


async def test_s2_unconfirmed_identity_never_power_cycles(tmp_path, monkeypatch):
    """Deferred + enforced + the write failed before any MAC was printed: the job
    fails closed (BoardIdentityError) without the hub-power recovery, which could
    power-cycle a board that is not ours."""
    from hil_controller.adapters import esp_native_usb as enu

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(enu.asyncio, "sleep", _instant)
    pi = FailingS2Pi(APP, after_touch=ROM_OTG)
    ctx = _s2_ctx(pi, dict(METRO), esptool_cli="v5", identity_path=str(tmp_path / "i.json"))
    with pytest.raises(BoardIdentityError, match="no hub-power recovery"):
        await run_stages(
            [
                {"type": "enter_bootloader", "entry": "native_usb"},
                {"type": "flash", "offset": "0x0", "erase_all": True, "before": "no_reset",
                 "after": "watchdog_reset", "min_retry_s": 0},
            ],
            ctx,
        )
    assert not any("solenoid" in " ".join(c) for c in pi.calls)


async def test_s2_boot_out_match_still_checks_the_session_but_tolerates_no_mac(
    tmp_path, monkeypatch
):
    from hil_controller.adapters import esp_native_usb as enu

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(enu.asyncio, "sleep", _instant)
    _boot_out_reader(monkeypatch, BOOT_OUT_METRO)
    pi = S2Pi(APP, after_touch=ROM_OTG)
    orig = pi._exec

    async def no_banner(argv: list[str], **kw: Any) -> MagicMock:
        if argv[1:3] == ["-m", "esptool"] and "write-flash" in argv:
            pi.calls.append(list(argv))
            return _result(0, stdout="Wrote 1000 bytes\nHash of data verified.\n")
        return await orig(argv, **kw)

    pi.exec = AsyncMock(side_effect=no_banner)
    ctx = _s2_ctx(
        pi, dict(METRO), esptool_cli="v5", identity_path=str(tmp_path / "i.json"),
        msc_filter="usb-0:1.1.3:",
    )
    await run_stages(
        [
            {"type": "enter_bootloader", "entry": "native_usb"},
            {"type": "flash", "offset": "0x0", "before": "no_reset", "after": "watchdog_reset"},
        ],
        ctx,
    )
    assert ctx.identity_deferred_mode == ""
