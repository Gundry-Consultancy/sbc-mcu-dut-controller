"""Host reboot never cuts hub-feeding channels; a blank DUT is not a host wedge.

Regression cover for the 2026-12-09 rpi-hil003 incident: an erased Metro
ESP32-S2 fell off USB, the controller called that a host USB wedge, and the auto
host reboot ran ``~/all_off.sh`` over solenoid channels 0-6, including ch0, which
powers a whole cascaded hub (a 10-port CH334 at 1-1.1.1).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from hil_controller import host_recovery as hr
from hil_controller.adapters.bench_stages import (
    BenchContext,
    DutLostError,
    HostUsbWedgedError,
    StageError,
    _recover_download_via_hub,
    run_stages,
)
from hil_controller.adapters.flashers.base import Artifact, FlasherError
from hil_controller.db.connection import get_db, init_db
from hil_controller.hosts.base import ExecResult
from hil_controller.topology.drift import topology_drift
from hil_controller.topology.export import build_export_dict
from hil_controller.topology.seeder import seed_topology


async def _instant(_s: float) -> None:
    return None


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(hr.asyncio, "sleep", _instant)
    import hil_controller.adapters.bench_stages as bs

    monkeypatch.setattr(bs.asyncio, "sleep", _instant)


class _R:
    def __init__(self, exit_status: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.exit_status = exit_status
        self.stdout = stdout
        self.stderr = stderr


class HostSim:
    """A bench Pi: solenoid channels gate parts of a USB tree (``ls`` of sysfs)."""

    def __init__(
        self,
        *,
        tree_by_pass: list[set[str]] | None = None,
        present: set[str] | None = None,
        dmesg: str = "",
    ) -> None:
        self.calls: list[str] = []
        self.tree_by_pass = tree_by_pass or [{"usb1", "1-1"}]
        self.present = present if present is not None else set()
        self.dmesg = dmesg
        self._ls = 0

    async def exec(self, argv: list[str], **_kw: Any) -> _R:
        joined = " ".join(argv)
        self.calls.append(joined)
        if argv[:2] == ["ls", "-1"]:
            tree = self.tree_by_pass[min(self._ls, len(self.tree_by_pass) - 1)]
            self._ls += 1
            return _R(0, "\n".join(sorted(tree | {f"{t}:1.0" for t in tree})))
        if argv[:2] == ["test", "-e"]:
            return _R(0 if argv[2] in self.present else 1)
        if "dmesg" in joined:
            return _R(0, self.dmesg)
        return _R(0)

    def presses(self) -> list[str]:
        return [c for c in self.calls if "turn_o" in c or "all_o" in c or "uhubctl" in c]


# --------------------------------------------------------------------------- #
# reboot_host: device channels only, never a hub feed, no all_off / all_on
# --------------------------------------------------------------------------- #


async def test_reboot_never_switches_hub_feed_channel_sequential(no_sleep) -> None:
    host = HostSim(present={"/dev/a1", "/dev/a2"})
    ok = await hr.reboot_host(
        host,
        channel_nodes=[(0, "/dev/revtft"), (1, "/dev/a1"), (2, "/dev/a2")],
        hub_feed_channels=[0],
        wait_back_s=4,
        poll_s=2,
    )
    assert ok
    presses = host.presses()
    assert not any("all_off" in c or "all_on" in c for c in presses)
    assert not any(c.endswith(".sh 0") for c in presses), presses
    # nothing pressed before the reboot (pre_off is opt-in, default off). The
    # sim's nodes never leave the bus, so each OFF had no effect: the channel is
    # pressed back ON (two short presses) and the result reports it (not a
    # failed power-up).
    assert presses == [
        "bash -lc ~/turn_on.sh 1",
        "bash -lc ~/turn_off.sh 1",
        "bash -lc ~/turn_on.sh 1",
        "bash -lc ~/turn_on.sh 1",
        "bash -lc ~/turn_on.sh 2",
        "bash -lc ~/turn_off.sh 2",
        "bash -lc ~/turn_on.sh 2",
        "bash -lc ~/turn_on.sh 2",
    ]
    assert [m.split(" (")[0] for m in ok.power_off_ineffective] == [
        "power-off had no effect on /dev/a1",
        "power-off had no effect on /dev/a2",
    ]


async def test_reboot_without_channels_switches_nothing(no_sleep) -> None:
    """No channel map used to mean a blind all_on; now it means no presses."""
    host = HostSim()
    assert await hr.reboot_host(host, channel_nodes=None, wait_back_s=4, poll_s=2)
    assert host.presses() == []
    assert "sudo reboot" in host.calls


async def test_cascade_runs_two_passes_minimum_and_until_tree_is_stable(no_sleep) -> None:
    # Pass 1 enumerates the first Genesys hub only; pass 2 the second section;
    # pass 3 the Maker hub behind it; pass 4 = no change -> stop.
    base = {"usb1", "1-1"}
    p1 = base | {"1-1.2", "1-1.3"}
    p2 = p1 | {"1-1.1", "1-1.1.2", "1-1.1.3"}
    p3 = p2 | {"1-1.1.1", "1-1.1.1.2"}
    host = HostSim(tree_by_pass=[p1, p2, p3, p3], present={"/dev/revtft"})
    ok = await hr.reboot_host(
        host,
        channel_nodes=[(1, "/dev/a1"), (2, "/dev/a2"), (4, "/dev/a4")],
        hub_feed_channels=[0],
        power_up={"mode": "cascade", "order": [4, 5, 0, 1, 2], "max_passes": 6},
        device_nodes=["/dev/revtft"],
        wait_back_s=4,
        poll_s=2,
    )
    assert ok
    ons = [c for c in host.presses() if "turn_on" in c]
    # hub-feed ch0 skipped even though listed in order; 4 passes in order
    assert ons == [f"bash -lc ~/turn_on.sh {c}" for c in [4, 5, 1, 2] * 4]
    # nothing switched off after the reboot: ports stay on
    reboot_at = host.calls.index("sudo reboot")
    assert not any("turn_off" in c for c in host.calls[reboot_at:])
    # the always-on node behind the feed was probed passively after the cascade
    assert host.calls[-1] in ("test -e /dev/revtft", "test -e /dev/a4")


async def test_cascade_stops_at_min_passes_when_already_stable(no_sleep) -> None:
    tree = {"usb1", "1-1", "1-1.2"}
    host = HostSim(tree_by_pass=[tree])
    snaps = await hr.cascade_power_up(host, channels=[4], min_passes=2, max_passes=5)
    assert len(snaps) == 2
    assert host.presses() == ["bash -lc ~/turn_on.sh 4"] * 2


async def test_cascade_caps_at_max_passes(no_sleep) -> None:
    trees = [{"usb1", f"1-1.{i}"} for i in range(10)]  # never stable
    host = HostSim(tree_by_pass=trees)
    snaps = await hr.cascade_power_up(host, channels=[1], min_passes=2, max_passes=3)
    assert len(snaps) == 3


async def test_cascade_uhubctl_only_once_hub_enumerated(no_sleep) -> None:
    p1 = {"usb1", "1-1"}
    p2 = p1 | {"1-1.1.1"}
    host = HostSim(tree_by_pass=[p1, p1, p2, p2, p2])
    await hr.cascade_power_up(
        host,
        channels=[1],
        uhubctl=[{"hub": "1-1.1.1", "ports": [1, 2]}],
        min_passes=2,
        max_passes=4,
    )
    uh = [c for c in host.calls if "uhubctl" in c]
    assert uh and all(c.startswith("sudo -n uhubctl -l 1-1.1.1 -p ") for c in uh)
    assert all(c.endswith("-a on") for c in uh)
    # the first pass saw no 1-1.1.1, so no uhubctl before the hub enumerated
    first_ls = host.calls.index("ls -1 /sys/bus/usb/devices")
    assert not any("uhubctl" in c for c in host.calls[:first_ls])


# --------------------------------------------------------------------------- #
# permanent human flags survive a host wedge + recovery
# --------------------------------------------------------------------------- #


async def test_wedge_and_recovery_keep_permanent_flags(tmp_path) -> None:
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    async with get_db(db_path) as db:
        await db.execute("INSERT INTO hosts (id, status) VALUES ('rpi-hil003','available')")
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, status, unavailable_kind, "
            "unavailable_reason) VALUES "
            "('metro','rpi-hil003','microcontroller','unavailable','permanent',"
            "'erased: needs BOOT+RESET'),"
            "('qtpy','rpi-hil003','microcontroller','available',NULL,NULL)"
        )
        await db.commit()
    await hr.mark_host_wedged(db_path, "rpi-hil003", "test")
    await hr.clear_host_recovered(db_path, "rpi-hil003")
    async with get_db(db_path) as db:
        cur = await db.execute(
            "SELECT id, status, unavailable_kind, unavailable_reason FROM devices ORDER BY id"
        )
        rows = {r["id"]: dict(r) for r in await cur.fetchall()}
    assert rows["metro"]["status"] == "unavailable"
    assert rows["metro"]["unavailable_kind"] == "permanent"
    assert rows["metro"]["unavailable_reason"] == "erased: needs BOOT+RESET"
    assert rows["qtpy"]["status"] == "available"


async def test_mark_device_lost_flags_only_the_device(tmp_path) -> None:
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    async with get_db(db_path) as db:
        await db.execute("INSERT INTO hosts (id, status) VALUES ('rpi-hil003','available')")
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, status) VALUES "
            "('metro','rpi-hil003','microcontroller','available'),"
            "('qtpy','rpi-hil003','microcontroller','available')"
        )
        await db.commit()
    reason = await hr.mark_device_lost(db_path, "metro", "needs BOOT+RESET")
    assert reason.startswith(hr.DUT_LOST_REASON_PREFIX)
    async with get_db(db_path) as db:
        host = await (await db.execute("SELECT status FROM hosts")).fetchone()
        cur = await db.execute("SELECT id, status, unavailable_kind FROM devices ORDER BY id")
        rows = {r["id"]: dict(r) for r in await cur.fetchall()}
    assert host["status"] == "available"  # never reboot_required
    assert rows["metro"]["status"] == "unavailable"
    assert rows["metro"]["unavailable_kind"] == "temporary"
    assert rows["qtpy"]["status"] == "available"


# --------------------------------------------------------------------------- #
# reconciler presence probe never switches a hub-feed channel
# --------------------------------------------------------------------------- #


class _ProbeHost(HostSim):
    def __init__(self) -> None:
        super().__init__(present=set())


async def test_probe_never_switches_hub_feed_even_when_forced(no_sleep) -> None:
    host = _ProbeHost()
    device = {
        "id": "revtft",
        "host_id": "rpi-hil003",
        "solenoid_channel": 0,
        "serial_port": "/dev/revtft",
        "force_power_probe": True,
    }
    ok, reason = await hr.probe_device_presence(
        device, lambda _h: host, active_power=True, force_power_probe=True, hub_feed=True
    )
    assert ok is False and "feeds a whole hub" in (reason or "")
    assert host.presses() == []


async def test_make_presence_probe_reads_hub_feeds_from_db(tmp_path, no_sleep) -> None:
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    async with get_db(db_path) as db:
        await db.execute(
            "INSERT INTO hosts (id, status, hub_feed_channels_json) "
            "VALUES ('rpi-hil003','available','[0]')"
        )
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, status, solenoid_channel, serial_port) "
            "VALUES ('revtft','rpi-hil003','microcontroller','unavailable',0,'/dev/revtft'),"
            "('metro','rpi-hil003','microcontroller','unavailable',2,'/dev/metro')"
        )
        await db.commit()
    host = _ProbeHost()
    probe = hr.make_presence_probe(db_path, lambda _h: host, active_power=True)
    await probe({"id": "revtft", "host_id": "rpi-hil003", "solenoid_channel": 0,
                 "serial_port": "/dev/revtft"})
    assert host.presses() == []
    await probe({"id": "metro", "host_id": "rpi-hil003", "solenoid_channel": 2,
                 "serial_port": "/dev/metro"})
    assert host.presses() == ["bash -lc ~/turn_on.sh 2", "bash -lc ~/turn_off.sh 2"]


# --------------------------------------------------------------------------- #
# topology round-trip of hub_feed_channels + power_up
# --------------------------------------------------------------------------- #

TOKEN = "test-token-for-ci"
TOPO = """\
hosts:
  - id: rpi-hil003
    addr: 10.0.0.3
    hub_feed_channels: [0]
    power_up: {mode: cascade, order: [4, 5, 6, 1, 2, 3]}
  - id: rpi-plain
    addr: 10.0.0.4
devices:
  - id: metro
    host_id: rpi-hil003
    kind: microcontroller
    solenoid_channel: 2
"""


async def test_hub_feed_and_power_up_seed_export_and_no_drift(tmp_path) -> None:
    topo = tmp_path / "topology.yaml"
    topo.write_text(TOPO)
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    await seed_topology(db_path, str(topo))
    feeds, power_up = await hr.host_power_layout(db_path, "rpi-hil003")
    assert feeds == frozenset({0})
    assert power_up == {"mode": "cascade", "order": [4, 5, 6, 1, 2, 3]}
    assert await hr.host_power_layout(db_path, "rpi-plain") == (frozenset(), {})
    hosts = {h["id"]: h for h in (await build_export_dict(db_path))["hosts"]}
    assert hosts["rpi-hil003"]["hub_feed_channels"] == [0]
    assert hosts["rpi-hil003"]["power_up"]["mode"] == "cascade"
    assert "hub_feed_channels" not in hosts["rpi-plain"]
    assert "power_up" not in hosts["rpi-plain"]
    assert (await topology_drift(db_path, str(topo)))["items"] == []
    async with get_db(db_path) as db:
        await db.execute("UPDATE hosts SET hub_feed_channels_json='[0, 3]' WHERE id='rpi-plain'")
        await db.commit()
    drift = await topology_drift(db_path, str(topo))
    assert [(i["id"], set(i["fields"])) for i in drift["items"]] == [
        ("rpi-plain", {"hub_feed_channels"})
    ]


async def test_hub_feed_round_trips_through_topology_save(tmp_path) -> None:
    from hil_controller.main import create_app

    topo = tmp_path / "topology.yaml"
    topo.write_text(TOPO)
    db_path = str(tmp_path / "save.db")
    await init_db(db_path)
    await seed_topology(db_path, str(topo))
    async with get_db(db_path) as db:
        await db.execute(
            "UPDATE hosts SET hub_feed_channels_json='[7]', "
            "power_up_json='{\"mode\": \"cascade\", \"min_passes\": 3}' WHERE id='rpi-plain'"
        )
        await db.commit()
    os.environ["HIL_DB_PATH"] = db_path
    app = create_app(db_path=db_path, topology_file="")
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with app.router.lifespan_context(app):
        app.state.topology_file = str(topo)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=headers
        ) as c:
            host = (await c.get("/v1/hosts/rpi-hil003")).json()
            assert host["hub_feed_channels"] == [0]
            assert host["power_up"]["mode"] == "cascade"
            saved = (await c.post("/v1/topology/save")).json()
            assert saved["written"] is True
            drift = (await c.get("/v1/topology/drift")).json()
    assert drift["summary"]["reverted_on_restart"] == 0
    hosts = {h["id"]: h for h in yaml.safe_load(Path(topo).read_text())["hosts"]}
    assert hosts["rpi-plain"]["hub_feed_channels"] == [7]
    assert hosts["rpi-plain"]["power_up"] == {"mode": "cascade", "min_passes": 3}
    assert hosts["rpi-hil003"]["hub_feed_channels"] == [0]
    fresh = str(tmp_path / "fresh.db")
    await init_db(fresh)
    await seed_topology(fresh, str(topo))
    assert await hr.host_power_layout(fresh, "rpi-plain") == (
        frozenset({7}),
        {"mode": "cascade", "min_passes": 3},
    )


def test_live_topology_marks_rpi_hil003_ch0_as_hub_feed() -> None:
    topo = yaml.safe_load(Path("run/topology.yaml").read_text(encoding="utf-8"))
    host = next(h for h in topo["hosts"] if h["id"] == "rpi-hil003")
    assert host["hub_feed_channels"] == [0]
    assert host["power_up"]["mode"] == "cascade"
    assert 0 not in host["power_up"]["order"]


# --------------------------------------------------------------------------- #
# wedge classification: evidence, not one missing DUT
# --------------------------------------------------------------------------- #


def test_host_controller_regex_ignores_per_device_errors() -> None:
    rx = hr.HOST_CONTROLLER_ERROR_RE
    assert not rx.search("usb 1-1.1.3: device descriptor read/64, error -71")
    assert not rx.search("usb 1-1.1.3: new full-speed USB device number 9 using dwc_otg")
    assert not rx.search("usb 1-1.1.3: USB disconnect, device number 9")
    assert rx.search("dwc2 3f980000.usb: dwc2_hc_chhltd_intr_dma: Channel 5 - ChHltd set, error")
    assert rx.search("xhci_hcd 0000:01:00.0: HC died; cleaning up")
    assert rx.search("dwc_otg: Timed out waiting for FSM")
    assert rx.search("xhci-hcd xhci-hcd.0.auto: xHCI host controller not responding, assume dead")


def test_parent_hub_busid() -> None:
    assert hr.parent_hub_busid("1-1.1.3") == "1-1.1"
    assert hr.parent_hub_busid("1-1") == "usb1"
    assert hr.parent_hub_busid("2-3") == "usb2"
    assert hr.parent_hub_busid(None) is None
    assert hr.parent_hub_busid("/dev/ttyACM0") is None


def _result(exit_status: int = 0, stdout: str = "") -> MagicMock:
    r = MagicMock(spec=ExecResult)
    r.exit_status = exit_status
    r.stdout = stdout
    r.stderr = ""
    return r


class _DeadFlasher:
    async def force_download_via_reset(self, **_kw: Any) -> bool:
        return False

    async def enter_download_mode(self, **_kw: Any) -> None:
        raise FlasherError("device did not enter download mode")


METRO_PORT = "/dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.3:1.0"


def _incident_ctx(*, present: set[str], dmesg: str = "", peers: list[str] | None = None):
    async def dut_exec(argv: list[str], **_kw: Any) -> MagicMock:
        if argv[:2] == ["test", "-e"]:
            return _result(0 if argv[2] in present else 1)
        if "dmesg" in " ".join(argv):
            return _result(0, dmesg)
        return _result(0)

    dut = AsyncMock()
    dut.exec = AsyncMock(side_effect=dut_exec)
    ctx = BenchContext(
        dut_transport=dut,
        hub_transport=dut,
        flash_serial_port=METRO_PORT,
        artifact=Artifact(path="/tmp/fw.bin", kind="combined_bin", offset=0),
        device={"id": "mcu-metro-lcd-16x2", "solenoid_channel": 2, "hub_port_path": "1-1.1.3",
                "serial_port": METRO_PORT},
        hub_feed_channels=frozenset({0}),
        host_peer_nodes=peers or [],
    )
    ctx.make_flasher = lambda _which: _DeadFlasher()  # type: ignore[method-assign]
    return ctx, dut


async def test_incident_replay_erased_s2_is_dut_lost_not_host_wedge(no_sleep) -> None:
    """The 2026-12-09 S2 retry: erase OK, the flash reset knocked the blank S2 off
    USB. Parent hub 1-1.1 and the always-on CH334 tree were still there and dmesg
    only had per-device errors. That is DutLostError, never HostUsbWedgedError."""
    revtft = "/dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.1.2:1.0"
    ctx, _dut = _incident_ctx(
        present={"/sys/bus/usb/devices/1-1.1", revtft},
        dmesg="usb 1-1.1.3: device descriptor read/64, error -71\n"
        "usb 1-1-port3: unable to enumerate USB device\n",
        peers=[revtft],
    )
    ctx.dut_disturbed = "erase"
    with pytest.raises(DutLostError) as info:
        await _recover_download_via_hub({}, ctx, reason="flash write wedged")
    assert not isinstance(info.value, HostUsbWedgedError)
    msg = str(info.value)
    assert "right after this job's erase" in msg
    assert "BOOT+RESET" in msg and "NOT flagged" in msg
    assert "parent hub 1-1.1 present" in msg


async def test_missing_always_on_peer_is_wedge_evidence(no_sleep) -> None:
    """A peer gone TOGETHER with its parent hub (1-1.1.1 off the bus) is evidence."""
    revtft = "/dev/serial/by-path/revtft"
    ctx, _ = _incident_ctx(
        present={"/sys/bus/usb/devices/1-1.1"}, peers=[(revtft, "1-1.1.1")]
    )
    ctx.dut_disturbed = "erase"
    with pytest.raises(HostUsbWedgedError, match="always-on peer"):
        await _recover_download_via_hub({}, ctx, reason="flash write wedged")


async def test_maker_hub_ports_dark_under_present_hub_is_not_a_wedge(no_sleep) -> None:
    """The Maker hub controller reset: all six DUT ports dark, hub 1-1.1.1 still
    enumerated. A Pi reboot would not bring them back: never a host wedge."""
    peers = [(f"/dev/serial/by-path/maker{n}", "1-1.1.1") for n in range(2, 8)]
    ctx, _ = _incident_ctx(
        present={"/sys/bus/usb/devices/1-1.1", "/sys/bus/usb/devices/1-1.1.1"}, peers=peers
    )
    with pytest.raises(DutLostError, match="downstream hub ports off") as info:
        await _recover_download_via_hub({}, ctx, reason="flash write wedged")
    assert not isinstance(info.value, HostUsbWedgedError)
    assert "0/6 always-on peer(s) missing" in str(info.value)
    # A-35: the advice names the hub's ports, not a blank native-USB board
    assert "the hub's downstream ports are off" in str(info.value)
    assert "power-up" in str(info.value)
    assert "BOOT+RESET" not in str(info.value)


async def test_peer_with_unknown_parent_is_never_wedge_evidence(no_sleep) -> None:
    ctx, _ = _incident_ctx(
        present={"/sys/bus/usb/devices/1-1.1"}, peers=["/dev/serial/by-path/revtft"]
    )
    with pytest.raises(DutLostError):
        await _recover_download_via_hub({}, ctx, reason="flash write wedged")


async def test_host_controller_errors_are_wedge_evidence(no_sleep) -> None:
    ctx, _ = _incident_ctx(
        present={"/sys/bus/usb/devices/1-1.1"},
        dmesg="dwc2 3f980000.usb: Channel 3 - ChHltd set, error\n",
    )
    with pytest.raises(HostUsbWedgedError, match="host-controller error"):
        await _recover_download_via_hub({}, ctx, reason="touch + USB-JTAG reset failed")


async def test_usbip_dut_never_reads_local_sysfs_as_evidence(no_sleep) -> None:
    """A bridge DUT's busid is not in the receiver's sysfs: no 'parent missing'."""
    ctx, _ = _incident_ctx(present=set())
    ctx.usb_on_dut_host = False
    with pytest.raises(DutLostError):
        await _recover_download_via_hub({}, ctx, reason="touch + USB-JTAG reset failed")


# --------------------------------------------------------------------------- #
# stages never switch a hub-feed channel
# --------------------------------------------------------------------------- #


def _feed_ctx(dut: Any) -> BenchContext:
    return BenchContext(
        dut_transport=dut,
        hub_transport=dut,
        flash_serial_port="/dev/serial/by-path/revtft",
        device={"id": "revtft", "model": "Feather ESP32-S3 Reverse TFT", "solenoid_channel": 0,
                "flasher": "esptool"},
        hub_feed_channels=frozenset({0}),
    )


def _solenoid_calls(dut: AsyncMock) -> list[str]:
    return [" ".join(c.args[0]) for c in dut.exec.call_args_list
            if "solenoid_hub_cli" in " ".join(c.args[0])]


async def test_power_cycle_on_hub_feed_channel_uses_esptool_reset(no_sleep) -> None:
    dut = AsyncMock()
    dut.exec = AsyncMock(return_value=_result(0, "Chip type: ESP32-S3"))
    ctx = _feed_ctx(dut)
    await run_stages([{"type": "power_cycle"}], ctx)
    assert _solenoid_calls(dut) == []
    assert any("watchdog_reset" in " ".join(c.args[0]) for c in dut.exec.call_args_list)


async def test_recovery_refuses_to_cycle_hub_feed_channel(no_sleep) -> None:
    dut = AsyncMock()
    dut.exec = AsyncMock(return_value=_result(0))
    ctx = _feed_ctx(dut)
    with pytest.raises(StageError, match="feeds a whole hub"):
        await _recover_download_via_hub({}, ctx, reason="touch failed")
    assert _solenoid_calls(dut) == []


async def test_job_power_skips_hub_feed_channel(tmp_path) -> None:
    from hil_controller.adapters.firmware_bench import FirmwareBenchAdapter

    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    async with get_db(db_path) as db:
        await db.execute(
            "INSERT INTO hosts (id, status, hub_feed_channels_json) "
            "VALUES ('rpi-hil003','available','[0]')"
        )
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, status, solenoid_channel, serial_port) "
            "VALUES ('revtft','rpi-hil003','microcontroller','available',0,'/dev/revtft'),"
            "('s2tft','rpi-hil003','microcontroller','available',NULL,'/dev/s2tft'),"
            "('metro','rpi-hil003','microcontroller','available',2,'/dev/metro')"
        )
        await db.commit()
    hub = AsyncMock()
    hub.exec = AsyncMock(return_value=_result(0))
    adapter = FirmwareBenchAdapter(
        controller_transport=AsyncMock(),
        dut_transport=hub,
        hub_transport=hub,
        job_id="j1",
        device={"id": "revtft", "host_id": "rpi-hil003", "solenoid_channel": 0},
        params={},
    )
    adapter._db_path = db_path
    adapter._sink = lambda *_a: None  # type: ignore[method-assign]
    await adapter._load_host_power_context()
    assert adapter._hub_feeds == frozenset({0})
    # always-on peers: s2tft (no channel). metro is on-demand ch2, so not a peer.
    assert adapter._peer_nodes == [("/dev/s2tft", None)]
    await adapter._power_on_dut()
    await adapter._power_off_dut()
    assert hub.exec.await_count == 0


def test_seeder_hub_feed_parsing() -> None:
    from hil_controller.topology.seeder import hub_feed_channels

    assert hub_feed_channels({}) == []
    assert hub_feed_channels({"hub_feed_channels": 0}) == [0]
    assert hub_feed_channels({"hub_feed_channels": ["3", 0, 3]}) == [0, 3]
    assert json.dumps(hub_feed_channels({"hub_feed_channels": [0]})) == "[0]"


async def test_peer_rebooting_for_a_moment_is_not_wedge_evidence(no_sleep) -> None:
    """The revtft re-enumerates every 40-90 s while its broker is gone: a peer
    absent on one look but back on the next must not get the host flagged."""
    revtft = "/dev/serial/by-path/revtft"
    looks = {"n": 0}

    async def dut_exec(argv: list[str], **_kw: Any) -> MagicMock:
        if argv[:2] == ["test", "-e"]:
            if argv[2] == revtft:
                looks["n"] += 1
                return _result(1 if looks["n"] == 1 else 0)  # gone once, then back
            return _result(0 if argv[2] == "/sys/bus/usb/devices/1-1.1" else 1)
        return _result(0, "")

    ctx, dut = _incident_ctx(present=set(), peers=[revtft])
    dut.exec = AsyncMock(side_effect=dut_exec)
    with pytest.raises(DutLostError, match="0/1 always-on peer"):
        await _recover_download_via_hub({}, ctx, reason="flash write wedged")
    assert looks["n"] == 2


async def test_old_host_controller_errors_are_not_evidence(no_sleep) -> None:
    """A dwc2 error from an hour before the failure says nothing about it."""
    ctx, _ = _incident_ctx(
        present={"/sys/bus/usb/devices/1-1.1"},
        dmesg="uptime=5000.00\n"
        "[ 1400.123456] dwc2 3f980000.usb: Channel 3 - ChHltd set, error\n"
        "[ 4990.000000] usb 1-1.1.3: USB disconnect, device number 9\n",
    )
    with pytest.raises(DutLostError, match="no host-controller errors"):
        await _recover_download_via_hub({}, ctx, reason="touch + USB-JTAG reset failed")
    recent, _ = _incident_ctx(
        present={"/sys/bus/usb/devices/1-1.1"},
        dmesg="uptime=5000.00\n"
        "[ 4995.000000] dwc2 3f980000.usb: Channel 3 - ChHltd set, error\n",
    )
    with pytest.raises(HostUsbWedgedError):
        await _recover_download_via_hub({}, recent, reason="touch + USB-JTAG reset failed")
