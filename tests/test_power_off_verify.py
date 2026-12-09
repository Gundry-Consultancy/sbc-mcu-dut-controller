"""Power-off verification + per-host solenoid timing.

An OFF that leaves the DUT enumerated (a solenoid that no longer actuates, a
back-powered board) must fail as ``power_control_ineffective`` (infra, never a
verdict or a host wedge) after restoring power to ON, in every
power-off-then-on path. ``require_power_drop: false`` tolerates it.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from hil_controller.adapters.power_verify import (
    PowerOffIneffectiveError,
    await_absent,
    power_off_ineffective_message,
)
from hil_controller.adapters.solenoid_hub import (
    SolenoidTiming,
    host_solenoid_timing,
    solenoid_hub_for_host,
)
from hil_controller.db.connection import get_db, init_db
from hil_controller.topology.drift import topology_drift
from hil_controller.topology.export import build_export_dict
from hil_controller.topology.seeder import seed_topology

TOPO = """\
hosts:
  - id: rpi-hil003
    addr: 10.0.0.3
    solenoid_timing: {off_hold_s: 4.0, normalise_gap_s: 3.5}
  - id: rpi-plain
    addr: 10.0.0.4
  - id: rpi-typo
    addr: 10.0.0.5
    solenoid_timing: {hold: 4.0}
"""


# --------------------------------------------------------------------------- #
# power_verify primitives                                                     #
# --------------------------------------------------------------------------- #


def test_message_names_device_backend_and_infra() -> None:
    msg = power_off_ineffective_message("mcu-metro", "solenoid ch 2", 10)
    assert msg.startswith(
        "power-off had no effect on mcu-metro (solenoid ch 2): device still enumerated"
    )
    assert "power_control_ineffective" in msg
    assert "not a test verdict" in msg
    err = PowerOffIneffectiveError(device="d", backend="b", timeout_s=1)
    assert err.code == "power_control_ineffective"
    assert not isinstance(err, OSError)


async def test_await_absent_counts_probe_errors_as_present() -> None:
    calls: list[int] = []

    async def flaky() -> bool:
        calls.append(1)
        raise RuntimeError("ssh dropped")

    assert await await_absent(flaky, timeout_s=2, poll_s=0.5) is False
    assert len(calls) == 5  # 4 intervals + the first check


async def test_await_absent_true_once_gone_and_stays_gone() -> None:
    # One absent poll is not enough (see test_power_off_sustained.py); a DUT
    # that leaves and stays gone for absent_confirm_s (4 s) is.
    states = iter([True, True] + [False] * 9)

    async def present() -> bool:
        return next(states)

    assert await await_absent(present, timeout_s=10, poll_s=0.5) is True


# --------------------------------------------------------------------------- #
# Per-host timing: topology -> DB -> adapter, export, drift                    #
# --------------------------------------------------------------------------- #


async def test_solenoid_timing_seed_export_load_and_no_drift(tmp_path) -> None:
    topo = tmp_path / "topology.yaml"
    topo.write_text(TOPO)
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    await seed_topology(db_path, str(topo))

    t = await host_solenoid_timing(db_path, "rpi-hil003")
    assert t == SolenoidTiming(off_hold_s=4.0, normalise_gap_s=3.5)
    assert await host_solenoid_timing(db_path, "rpi-plain") == SolenoidTiming()
    # invalid mapping: logged and ignored at seed time, host uses the defaults
    assert await host_solenoid_timing(db_path, "rpi-typo") == SolenoidTiming()
    assert await host_solenoid_timing(db_path, "nope") == SolenoidTiming()

    hub = await solenoid_hub_for_host(db_path, "rpi-hil003", transport=object())
    assert hub.timing.off_hold_s == 4.0

    hosts = {h["id"]: h for h in (await build_export_dict(db_path))["hosts"]}
    assert hosts["rpi-hil003"]["solenoid_timing"] == {"normalise_gap_s": 3.5, "off_hold_s": 4.0}
    assert "solenoid_timing" not in hosts["rpi-plain"]

    drift = await topology_drift(db_path, str(topo))
    assert [i["id"] for i in drift["items"]] == ["rpi-typo"]  # YAML value never stored
    async with get_db(db_path) as db:
        await db.execute(
            "UPDATE hosts SET solenoid_timing_json='{\"off_hold_s\": 6.0}' WHERE id='rpi-plain'"
        )
        await db.commit()
    drift = await topology_drift(db_path, str(topo))
    assert {(i["id"], tuple(i["fields"])) for i in drift["items"]} >= {
        ("rpi-plain", ("solenoid_timing",))
    }


async def test_host_solenoid_timing_bad_db_value_falls_back(tmp_path) -> None:
    topo = tmp_path / "topology.yaml"
    topo.write_text(TOPO)
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    await seed_topology(db_path, str(topo))
    async with get_db(db_path) as db:
        await db.execute(
            "UPDATE hosts SET solenoid_timing_json='{\"off_hold_s\": -1}' WHERE id='rpi-plain'"
        )
        await db.commit()
    assert await host_solenoid_timing(db_path, "rpi-plain") == SolenoidTiming()


# --------------------------------------------------------------------------- #
# Reconciler probe + host power-up (turn_off.sh paths)                         #
# --------------------------------------------------------------------------- #


class _PowerSim:
    """A host whose solenoid either drops the node on turn_off.sh or does nothing."""

    def __init__(self, node: str, *, off_works: bool) -> None:
        self.node = node
        self.off_works = off_works
        self.powered = False
        self.calls: list[str] = []

    async def exec(self, argv: list[str], **_kw: object) -> MagicMock:
        joined = " ".join(argv)
        self.calls.append(joined)
        r = MagicMock()
        r.stdout = ""
        r.stderr = ""
        r.exit_status = 0
        if "turn_on.sh" in joined:
            self.powered = True
        elif "turn_off.sh" in joined and self.off_works:
            self.powered = False
        elif argv[:2] == ["test", "-e"]:
            r.exit_status = 0 if (self.powered and argv[2] == self.node) else 1
        return r

    def presses(self) -> list[str]:
        return [c for c in self.calls if "turn_o" in c]


@pytest.fixture
def no_hr_sleep(monkeypatch):
    import hil_controller.host_recovery as hr

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(hr.asyncio, "sleep", _instant)


def test_turn_off_command_passes_host_timing() -> None:
    from hil_controller.host_recovery import turn_off_command

    assert turn_off_command("~/turn_off.sh", 2) == "~/turn_off.sh 2"
    assert turn_off_command("~/turn_off.sh", 2, SolenoidTiming()) == "~/turn_off.sh 2"
    t = SolenoidTiming(off_hold_s=4.0, normalise_gap_s=3.5)
    assert turn_off_command("~/turn_off.sh", 2, t) == (
        "HIL_SOLENOID_NORMALISE_GAP_S=3.5 ~/turn_off.sh 2 4.0"
    )


async def test_presence_probe_off_without_effect_restores_on_and_reports(no_hr_sleep) -> None:
    from hil_controller.host_recovery import probe_device_presence

    host = _PowerSim("/dev/metro", off_works=False)
    device = {
        "id": "mcu-metro",
        "host_id": "rpi-hil003",
        "serial_port": "/dev/metro",
        "solenoid_channel": 2,
    }
    present, reason = await probe_device_presence(device, lambda _h: host)
    assert present is True  # the device IS there; its power switch is what's broken
    assert reason is not None
    assert reason.startswith("power-off had no effect on /dev/metro (solenoid ch 2)")
    assert host.presses() == [
        "bash -lc ~/turn_on.sh 2",
        "bash -lc ~/turn_off.sh 2",
        "bash -lc ~/turn_on.sh 2",  # back to the known-ON state: two short presses
        "bash -lc ~/turn_on.sh 2",
    ]


async def test_presence_probe_off_that_works_is_silent(no_hr_sleep) -> None:
    from hil_controller.host_recovery import probe_device_presence

    host = _PowerSim("/dev/metro", off_works=True)
    device = {"id": "m", "host_id": "h", "serial_port": "/dev/metro", "solenoid_channel": 2}
    assert await probe_device_presence(device, lambda _h: host) == (True, None)
    assert host.presses() == ["bash -lc ~/turn_on.sh 2", "bash -lc ~/turn_off.sh 2"]


async def test_power_up_reports_ineffective_off_without_failing(no_hr_sleep) -> None:
    from hil_controller.host_recovery import power_up_host

    host = _PowerSim("/dev/a1", off_works=False)
    res = await power_up_host(host, channel_nodes=[(1, "/dev/a1")], poll_s=1, channel_settle_s=2)
    assert res.ok
    assert res.nodes == {"/dev/a1": True}
    assert len(res.power_off_ineffective) == 1
    assert "power_control_ineffective" in res.describe()
    assert res.as_dict()["power_off_ineffective"] == res.power_off_ineffective
    assert host.presses()[-1] == "bash -lc ~/turn_on.sh 1"


# --------------------------------------------------------------------------- #
# Bench stages: power_cycle, recovery, bridge                                 #
# --------------------------------------------------------------------------- #

NODE = "/dev/serial/by-path/platform-usb-0:1.1.3:1.0"


class _Bench:
    """One transport for the DUT host + its solenoid hub with shared power state.

    A long press (CLI ``port_on <ch> --on-duration``) drops the DUT when the
    solenoid works; a short press brings it back. ``test -e`` reports it.
    """

    def __init__(self, *, effective: bool) -> None:
        self.effective = effective
        self.powered = True
        self.calls: list[list[str]] = []

    async def exec(self, argv: list[str], **_kw: object) -> MagicMock:
        self.calls.append(list(argv))
        r = MagicMock()
        r.stdout = r.stderr = ""
        r.exit_status = 0
        if len(argv) > 2 and argv[2] == "port_on" and self.effective:
            self.powered = "--on-duration" not in argv
        elif argv[:2] == ["test", "-e"]:
            r.exit_status = 0 if self.powered else 1
        return r

    def presses(self) -> list[list[str]]:
        return [a[2:] for a in self.calls if len(a) > 2 and a[2] in ("port_on", "port_off")]


def _bench_ctx(bench: _Bench, lines: list[str], **kw):
    from hil_controller.adapters.bench_stages import BenchContext

    ctx = BenchContext(
        dut_transport=bench,
        hub_transport=bench,
        flash_serial_port=NODE,
        device={"id": "mcu-metro-lcd-16x2", "solenoid_channel": 2},
        emit=lines.append,
        **kw,
    )
    ctx.log_serial_port = NODE
    return ctx


async def test_power_cycle_stage_fails_infra_when_off_has_no_effect() -> None:
    from hil_controller.adapters.bench_stages import (
        HostUsbWedgedError,
        PowerControlIneffectiveError,
        StageError,
        run_stages,
    )

    bench = _Bench(effective=False)
    lines: list[str] = []
    ctx = _bench_ctx(bench, lines)
    with pytest.raises(PowerControlIneffectiveError) as info:
        await run_stages([{"type": "power_cycle", "settle_s": 0}], ctx)
    assert isinstance(info.value, StageError)
    assert not isinstance(info.value, HostUsbWedgedError)
    assert str(info.value).startswith(
        "power-off had no effect on mcu-metro-lcd-16x2 (solenoid ch 2): device still enumerated"
    )
    # normalise ON x2, ONE long press (host default 3.0 s), then back ON (two
    # short presses); nothing more
    assert bench.presses() == [
        ["port_on", "2"],
        ["port_on", "2"],
        ["port_on", "2", "--on-duration", "3.0"],
        ["port_on", "2"],
        ["port_on", "2"],
    ]
    assert any(ln.startswith("ERROR: power-off had no effect") for ln in lines)


async def test_power_cycle_stage_require_power_drop_false_continues() -> None:
    from hil_controller.adapters.bench_stages import run_stages

    bench = _Bench(effective=False)
    lines: list[str] = []
    ctx = _bench_ctx(bench, lines)
    await run_stages(
        [{"type": "power_cycle", "settle_s": 0, "require_power_drop": False}], ctx
    )
    assert any("require_power_drop=false" in ln for ln in lines)
    assert bench.presses()[-1] == ["port_on", "2"]


async def test_power_cycle_stage_verified_and_uses_host_hold() -> None:
    from hil_controller.adapters.bench_stages import run_stages

    bench = _Bench(effective=True)
    lines: list[str] = []
    ctx = _bench_ctx(bench, lines, solenoid_timing=SolenoidTiming(off_hold_s=4.5))
    await run_stages([{"type": "power_cycle", "settle_s": 0}], ctx)
    assert ["port_on", "2", "--on-duration", "4.5"] in bench.presses()
    assert any("device disappeared after power-off" in ln for ln in lines)
    assert any("device re-enumerated" in ln for ln in lines)


async def test_recovery_power_cycle_without_effect_is_not_a_host_wedge() -> None:
    from hil_controller.adapters.bench_stages import (
        HostUsbWedgedError,
        PowerControlIneffectiveError,
        _recover_download_via_hub,
    )

    bench = _Bench(effective=False)
    lines: list[str] = []
    ctx = _bench_ctx(bench, lines)
    made: list[str] = []
    ctx.make_flasher = made.append  # type: ignore[method-assign,assignment]
    with pytest.raises(PowerControlIneffectiveError) as info:
        await _recover_download_via_hub({}, ctx, reason="touch failed")
    assert not isinstance(info.value, HostUsbWedgedError)
    assert made == []  # failed before any download-mode attempt or wedge check
    assert bench.presses()[-1] == ["port_on", "2"]


async def test_bridge_power_cycle_stage_without_effect_fails_infra() -> None:
    from hil_controller.adapters import bench_stages as bs

    class _Bridge:
        label = "bridge port 1-1.3"

        async def power_cycle(self, **kw):
            from hil_controller.adapters.power_verify import PowerOffIneffectiveError

            assert kw["require_power_drop"] is True
            assert kw["device"] == "mcu-metro-lcd-16x2"
            raise PowerOffIneffectiveError(
                device=kw["device"], backend=self.label, timeout_s=10
            )

    lines: list[str] = []
    ctx = _bench_ctx(_Bench(effective=True), lines)
    with pytest.raises(bs.PowerControlIneffectiveError, match="bridge port 1-1.3"):
        await bs._power_cycle_via_bridge({}, ctx, _Bridge())  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Teardown + manual (web) OFF                                                 #
# --------------------------------------------------------------------------- #


async def test_teardown_off_without_effect_is_reported_and_restored() -> None:
    from hil_controller.adapters.firmware_bench import FirmwareBenchAdapter

    bench = _Bench(effective=False)
    sink: list[str] = []
    adapter = FirmwareBenchAdapter.__new__(FirmwareBenchAdapter)
    adapter.device = {"id": "mcu-metro-lcd-16x2", "solenoid_channel": 2, "serial_port": NODE}
    adapter.hub_transport = bench
    adapter.dut_transport = bench
    adapter.params = {}
    adapter._hub_feeds = frozenset()
    adapter._solenoid_timing = None
    adapter._db_path = None
    adapter._emit = None
    adapter._bridge_power = lambda: None  # type: ignore[method-assign]
    adapter._sink = lambda _k, m: sink.append(m)  # type: ignore[method-assign]
    await adapter._power_off_dut()
    assert any("INFRA WARNING at teardown: power-off had no effect" in m for m in sink)
    assert not any("de-energised" in m for m in sink)
    assert bench.presses()[-1] == ["port_on", "2"]


async def test_web_reset_reports_off_without_effect(tmp_path) -> None:
    import os

    from httpx import ASGITransport, AsyncClient

    from hil_controller.main import create_app

    db_file = str(tmp_path / "web.db")
    os.environ["HIL_DB_PATH"] = db_file
    app = create_app(db_path=db_file)
    bench = _Bench(effective=False)
    async with app.router.lifespan_context(app):
        async with get_db(db_file) as db:
            await db.execute(
                "INSERT INTO hosts (id, addr, capabilities_json, status) "
                "VALUES ('rpi-hil003', '10.0.0.3', '[]', 'available')"
            )
            await db.execute(
                "INSERT INTO devices (id, host_id, kind, serial_port, solenoid_channel, "
                "capabilities_json, status, pool) VALUES ('mcu-metro', 'rpi-hil003', "
                "'microcontroller', ?, 2, '[]', 'available', 'public')",
                (NODE,),
            )
            await db.commit()
        registry = MagicMock()
        registry.transport_for = MagicMock(return_value=bench)
        app.state.host_registry = registry
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            cookies={"hil_token": "test-token-for-ci"},
        ) as c:
            r = await c.post("/ui/devices/mcu-metro/reset")
            assert "Power OFF had no effect" in r.text
            assert "power-off had no effect on mcu-metro (solenoid ch 2)" in r.text
            assert bench.presses()[-1] == ["port_on", "2"]
            r = await c.post("/ui/hosts/rpi-hil003/solenoid/ch/2/off")
            assert "Channel 2 OFF had no effect" in r.text
            bench.effective = True
            r = await c.post("/ui/hosts/rpi-hil003/solenoid/ch/2/cycle")
            assert "alert-success" in r.text and "Verified: mcu-metro left the bus" in r.text


async def test_manual_device_power_off_without_effect_fails_and_restores() -> None:
    """``/v1/devices/{id}/power`` + MCP ``device_power`` (device_power.DevicePower)."""
    from hil_controller.adapters.solenoid_hub import SolenoidHubAdapter
    from hil_controller.device_power import DevicePower, DevicePowerError

    bench = _Bench(effective=False)

    async def present() -> bool:
        return (await bench.exec(["test", "-e", NODE])).exit_status == 0

    power = DevicePower(
        "solenoid", "solenoid ch 2 on rpi-hil003", "mcu-metro",
        SolenoidHubAdapter(transport=bench), 2, present=present,
    )
    for action in ("off", "cycle"):
        with pytest.raises(DevicePowerError, match="power-off had no effect on mcu-metro"):
            await power.act(action)
        assert bench.presses()[-1] == ["port_on", "2"]
    bench.effective = True
    await power.act("cycle")  # a working switch: verified, back on
    assert bench.powered


# --------------------------------------------------------------------------- #
# Through the real callers: no FlasherError / wedge / retry loop on top       #
# --------------------------------------------------------------------------- #


async def test_enter_bootloader_recovery_surfaces_ineffective_off() -> None:
    from hil_controller.adapters.bench_stages import (
        HostUsbWedgedError,
        PowerControlIneffectiveError,
        run_stages,
    )
    from hil_controller.adapters.flashers.base import FlasherError

    class _Flasher:
        async def is_in_download_mode(self) -> bool:
            return False

        async def enter_download_mode(self, **_kw: object) -> None:
            raise FlasherError("touch did not land")

        async def force_download_via_reset(self, **_kw: object) -> bool:
            return False

    bench = _Bench(effective=False)
    lines: list[str] = []
    ctx = _bench_ctx(bench, lines)
    ctx.make_flasher = lambda _which: _Flasher()  # type: ignore[method-assign,assignment,return-value]
    with pytest.raises(PowerControlIneffectiveError) as info:
        await run_stages([{"type": "enter_bootloader", "diagnose": False}], ctx)
    assert not isinstance(info.value, (HostUsbWedgedError, FlasherError))
    long_presses = [p for p in bench.presses() if "--on-duration" in p]
    assert long_presses == [["port_on", "2", "--on-duration", "3.0"]]  # exactly one OFF


async def test_flash_write_wedge_recovery_surfaces_ineffective_off() -> None:
    from hil_controller.adapters.bench_stages import (
        BenchContext,
        HostUsbWedgedError,
        PowerControlIneffectiveError,
        run_stages,
    )
    from hil_controller.adapters.flashers.base import Artifact, FlasherError

    class _FlashBench(_Bench):
        async def exec(self, argv: list[str], **kw: object) -> MagicMock:
            r = await super().exec(argv, **kw)
            if "write_flash" in argv or "write-flash" in argv:
                r.exit_status = 1
                r.stdout = "Stub flasher running\nA fatal error occurred: wedged"
            return r

    bench = _FlashBench(effective=False)
    lines: list[str] = []
    ctx = BenchContext(
        dut_transport=bench,
        hub_transport=bench,
        flash_serial_port=NODE,
        artifact=Artifact(path="/tmp/combined.bin", kind="combined_bin", offset=0),
        esptool_chip="esp32s3",
        device={"id": "mcu-metro", "solenoid_channel": 2},
        emit=lines.append,
    )
    with pytest.raises(PowerControlIneffectiveError) as info:
        await run_stages(
            [{"type": "flash", "before": "no_reset", "after": "no_reset", "min_retry_s": 0}],
            ctx,
        )
    assert not isinstance(info.value, (HostUsbWedgedError, FlasherError))
    long_presses = [p for p in bench.presses() if "--on-duration" in p]
    assert len(long_presses) == 1  # one recovery attempt, no retry loop past it
    assert bench.presses()[-1] == ["port_on", "2"]
