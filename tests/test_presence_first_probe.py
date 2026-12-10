"""Presence first: the availability reconciler never switches power on a device
that is already enumerated.

Before any reconciler power action (solenoid channel or bridge hub port) the
probe checks passively. Present -> no power call, the device heals with the note
"present before power probe". Absent -> the existing active probe. Overrides:
``HIL_AVAIL_FORCE_POWER_PROBE`` (global) and the device field
``force_power_probe`` skip the pre-check. A solenoid channel shared by several
device records is never switched without the per-device field.
"""

from __future__ import annotations

import functools
import json
import os
from pathlib import Path
from typing import Any

import yaml
from httpx import ASGITransport, AsyncClient

from hil_controller import availability, host_recovery
from hil_controller.availability_reconciler import reconcile_once
from hil_controller.config import Settings
from hil_controller.db.connection import get_db, init_db
from hil_controller.topology.drift import topology_drift
from hil_controller.topology.export import build_export_dict
from hil_controller.topology.seeder import seed_topology
from tests.fake_esp_bridge import FakeBridge
from tests.test_presence_probe_power import (  # noqa: F401  (no_sleep is a fixture)
    RecordingTransport,
    _bridge_device,
    _port_posts,
    _registry,
    _solenoid_device,
    no_sleep,
)

PRESENT = "present before power probe"
ON_OFF = ["bash -lc ~/turn_on.sh 4", "bash -lc ~/turn_off.sh 4"]


class DirtyDmesgTransport(RecordingTransport):
    """Node present, but dmesg shows a USB error storm."""

    async def exec(self, argv: list[str], **kw: Any) -> Any:
        res = await super().exec(argv, **kw)
        if "dmesg" in " ".join(argv):
            res.stdout = "usb 1-1.2: device descriptor read/64, error -71\n"
        return res


def _lying_bridge() -> FakeBridge:
    """Port reads OFF but the device still enumerates (e.g. a ganged hub)."""
    fake = FakeBridge()
    fake._set_power("1-1.1", False)
    fake.devices["1-1.1"] = fake.parked.pop("1-1.1")
    fake.calls.clear()
    return fake


def _off_bridge() -> FakeBridge:
    fake = FakeBridge()
    fake._set_power("1-1.1", False)
    fake.calls.clear()
    return fake


# --------------------------------------------------------------------------- #
# present -> zero power calls
# --------------------------------------------------------------------------- #


async def test_present_solenoid_device_is_not_switched(no_sleep) -> None:
    ssh = RecordingTransport(powered=True)  # someone powered it by hand
    present, reason = await host_recovery.probe_device_presence(
        _solenoid_device(), _registry(ssh, FakeBridge())
    )
    assert (present, reason) == (True, PRESENT)
    assert ssh.power_calls() == []
    assert ssh.powered is True  # left on


async def test_present_bridge_device_is_not_switched_even_if_port_reads_off(no_sleep) -> None:
    fake = _lying_bridge()
    present, reason = await host_recovery.probe_device_presence(
        _bridge_device(), _registry(RecordingTransport(powered=False), fake)
    )
    assert (present, reason) == (True, PRESENT)
    assert _port_posts(fake) == []
    assert "1-1.1" in fake.devices


async def test_present_with_dirty_dmesg_is_unhealthy_without_power_calls(no_sleep) -> None:
    ssh = DirtyDmesgTransport(powered=True)
    present, reason = await host_recovery.probe_device_presence(
        _solenoid_device(), _registry(ssh, FakeBridge())
    )
    assert present is False
    assert reason is not None and "USB errors" in reason and PRESENT in reason
    assert ssh.power_calls() == []


# --------------------------------------------------------------------------- #
# absent -> the existing active probe
# --------------------------------------------------------------------------- #


async def test_absent_solenoid_device_gets_the_power_probe_and_is_put_back_off(no_sleep) -> None:
    ssh = RecordingTransport(powered=False)
    present, reason = await host_recovery.probe_device_presence(
        _solenoid_device(), _registry(ssh, FakeBridge())
    )
    assert (present, reason) == (True, None)
    assert ssh.power_calls() == ON_OFF
    assert ssh.powered is False  # on-demand device: restored to off


async def test_absent_bridge_device_gets_the_power_probe(no_sleep) -> None:
    fake = _off_bridge()
    present, _ = await host_recovery.probe_device_presence(
        _bridge_device(), _registry(RecordingTransport(powered=False), fake)
    )
    assert present is True
    assert _port_posts(fake) == ["/api/ports/1-1.1/on", "/api/ports/1-1.1/off"]
    assert fake.power["1-1.1"] is False


# --------------------------------------------------------------------------- #
# overrides
# --------------------------------------------------------------------------- #


def test_force_power_probe_setting_defaults_off(monkeypatch) -> None:
    monkeypatch.delenv("HIL_AVAIL_FORCE_POWER_PROBE", raising=False)
    assert Settings(_env_file=None).avail_force_power_probe is False
    monkeypatch.setenv("HIL_AVAIL_FORCE_POWER_PROBE", "true")
    assert Settings(_env_file=None).avail_force_power_probe is True


async def test_global_override_always_runs_the_power_probe(no_sleep) -> None:
    ssh = RecordingTransport(powered=True)
    fake = _lying_bridge()
    tf = _registry(ssh, fake)
    forced = functools.partial(host_recovery.probe_device_presence, force_power_probe=True)
    assert await forced(_solenoid_device(), tf) == (True, None)
    assert ssh.power_calls() == ON_OFF
    assert (await forced(_bridge_device(), tf))[0] is True
    assert _port_posts(fake) == ["/api/ports/1-1.1/on", "/api/ports/1-1.1/off"]


async def test_per_device_override_always_runs_the_power_probe(no_sleep) -> None:
    plain = RecordingTransport(powered=True)
    await host_recovery.probe_device_presence(_solenoid_device(), _registry(plain, FakeBridge()))
    assert plain.power_calls() == []

    forced = RecordingTransport(powered=True)
    device = dict(_solenoid_device(), force_power_probe=1)
    present, _ = await host_recovery.probe_device_presence(
        device, _registry(forced, FakeBridge())
    )
    assert present is True
    assert forced.power_calls() == ON_OFF

    fake = _lying_bridge()
    bridge_dev = dict(_bridge_device(), force_power_probe=True)
    await host_recovery.probe_device_presence(
        bridge_dev, _registry(RecordingTransport(powered=False), fake)
    )
    assert _port_posts(fake) == ["/api/ports/1-1.1/on", "/api/ports/1-1.1/off"]


async def test_overrides_never_re_enable_power_when_opted_out(no_sleep) -> None:
    ssh = RecordingTransport(powered=False)
    device = dict(_solenoid_device(), force_power_probe=1)
    present, _ = await host_recovery.probe_device_presence(
        device, _registry(ssh, FakeBridge()), active_power=False, force_power_probe=True
    )
    assert present is False
    assert ssh.power_calls() == []


# --------------------------------------------------------------------------- #
# shared solenoid channel
# --------------------------------------------------------------------------- #


async def test_shared_channel_is_never_switched(no_sleep) -> None:
    ssh = RecordingTransport(powered=False)
    tf = _registry(ssh, FakeBridge())
    present, reason = await host_recovery.probe_device_presence(
        _solenoid_device(), tf, shared_channel_with=["hub-board-a", "hub-board-b"]
    )
    assert present is False
    assert reason is not None and "shared with hub-board-a, hub-board-b" in reason
    assert ssh.power_calls() == []
    # Neither force_power_probe (global or per device) lifts the shared-channel
    # guard: since A-20 that is allow_shared_channel_probe's job alone ...
    present, _ = await host_recovery.probe_device_presence(
        _solenoid_device(), tf, force_power_probe=True, shared_channel_with=["hub-board-a"]
    )
    assert present is False and ssh.power_calls() == []
    present, reason = await host_recovery.probe_device_presence(
        dict(_solenoid_device(), force_power_probe=1), tf, shared_channel_with=["hub-board-a"]
    )
    assert present is False and ssh.power_calls() == []
    assert reason is not None and "set allow_shared_channel_probe to override" in reason
    # ... which does.
    present, _ = await host_recovery.probe_device_presence(
        dict(_solenoid_device(), allow_shared_channel_probe=1), tf,
        shared_channel_with=["hub-board-a"],
    )
    assert present is True and ssh.power_calls() == ON_OFF


async def test_allow_shared_channel_probe_keeps_presence_first(no_sleep) -> None:
    """A-20: allowing a shared channel does not skip the passive pre-check, so
    a present device heals without cutting its peers' power."""
    ssh = RecordingTransport(powered=True)
    present, reason = await host_recovery.probe_device_presence(
        dict(_solenoid_device(), allow_shared_channel_probe=True),
        _registry(ssh, FakeBridge()), shared_channel_with=["peer"],
    )
    assert (present, reason) == (True, PRESENT)
    assert ssh.power_calls() == []


async def test_both_flags_force_the_probe_on_a_shared_channel(no_sleep) -> None:
    """Both set = the old combined meaning: no pre-check, shared channel switched."""
    ssh = RecordingTransport(powered=True)
    present, _ = await host_recovery.probe_device_presence(
        dict(_solenoid_device(), force_power_probe=1, allow_shared_channel_probe=1),
        _registry(ssh, FakeBridge()), shared_channel_with=["peer"],
    )
    assert present is True
    assert ssh.power_calls() == ON_OFF  # powered, but probed anyway


async def test_shared_channel_present_device_still_heals_passively(no_sleep) -> None:
    ssh = RecordingTransport(powered=True)
    present, reason = await host_recovery.probe_device_presence(
        _solenoid_device(), _registry(ssh, FakeBridge()), shared_channel_with=["other"]
    )
    assert (present, reason) == (True, PRESENT)
    assert ssh.power_calls() == []


async def _seed(db_path: str, devices: list[dict[str, Any]]) -> None:
    await init_db(db_path)
    async with get_db(db_path) as db:
        await db.execute(
            "INSERT INTO hosts (id, status) VALUES ('rpi-hil003','available'), "
            "('rpi-hil006','available'), ('bridge-s31','available')"
        )
        for dev in devices:
            await db.execute(
                "INSERT INTO devices (id, host_id, hub_host_id, kind, status, "
                "unavailable_kind, unavailable_reason, solenoid_channel, serial_port, "
                "hub_port_path, power_control, force_power_probe, retry_attempts) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)",
                (
                    dev["id"],
                    dev["host_id"],
                    dev.get("hub_host_id"),
                    dev["kind"],
                    dev.get("status", availability.STATUS_UNAVAILABLE),
                    availability.TEMPORARY
                    if dev.get("status", availability.STATUS_UNAVAILABLE)
                    != availability.STATUS_AVAILABLE
                    else None,
                    "host unreachable",
                    dev.get("solenoid_channel"),
                    dev.get("serial_port"),
                    dev.get("hub_port_path"),
                    dev.get("power_control"),
                    1 if dev.get("force_power_probe") else 0,
                ),
            )
        await db.commit()


async def _rows(db_path: str) -> dict[str, dict[str, Any]]:
    async with get_db(db_path) as db:
        cur = await db.execute("SELECT * FROM devices")
        return {r["id"]: dict(r) for r in await cur.fetchall()}


async def test_solenoid_channel_peers_matches_host_and_channel(tmp_path) -> None:
    db_path = str(tmp_path / "p.db")
    me = _solenoid_device()
    await _seed(
        db_path,
        [
            me,
            # same host + channel, already available: still a peer
            dict(me, id="hub-board", status=availability.STATUS_AVAILABLE),
            # same channel number on another host: not a peer
            dict(me, id="elsewhere", host_id="rpi-hil006"),
            # same host, other channel: not a peer
            dict(me, id="other-ch", solenoid_channel=5),
            # host_id elsewhere but powered from rpi-hil003 (hub_host_id): a peer
            dict(me, id="via-hub", host_id="rpi-hil006", hub_host_id="rpi-hil003"),
        ],
    )
    assert await host_recovery.solenoid_channel_peers(db_path, me) == ["hub-board", "via-hub"]
    assert await host_recovery.solenoid_channel_peers(db_path, _bridge_device()) == []


async def test_reconcile_skips_power_on_shared_channel(tmp_path, no_sleep) -> None:
    db_path = str(tmp_path / "r.db")
    me = _solenoid_device()
    await _seed(db_path, [me, dict(me, id="hub-board", status=availability.STATUS_AVAILABLE)])
    ssh = RecordingTransport(powered=False)
    probe = host_recovery.make_presence_probe(
        db_path, _registry(ssh, FakeBridge()), active_power=True, force_power_probe=True
    )
    await reconcile_once(db_path, probe=probe, max_attempts=3, window_s=180)
    assert ssh.power_calls() == []
    row = (await _rows(db_path))["mcu-solenoid"]
    assert row["status"] == availability.STATUS_UNAVAILABLE
    assert "shared with hub-board" in row["unavailable_reason"]


async def test_reconcile_per_device_override_from_db(tmp_path, no_sleep) -> None:
    """The per-device field is read from the device row the reconciler loads."""
    db_path = str(tmp_path / "r.db")
    await _seed(db_path, [dict(_solenoid_device(), force_power_probe=True)])
    ssh = RecordingTransport(powered=True)
    probe = host_recovery.make_presence_probe(db_path, _registry(ssh, FakeBridge()))
    await reconcile_once(db_path, probe=probe, max_attempts=3, window_s=180)
    assert ssh.power_calls() == ON_OFF
    assert (await _rows(db_path))["mcu-solenoid"]["status"] == availability.STATUS_AVAILABLE


async def test_reconcile_present_devices_heal_without_power_and_audit_reason(
    tmp_path, no_sleep
) -> None:
    db_path = str(tmp_path / "r.db")
    await _seed(db_path, [_solenoid_device(), _bridge_device()])
    ssh = RecordingTransport(powered=True)
    fake = _lying_bridge()
    probe = host_recovery.make_presence_probe(db_path, _registry(ssh, fake))
    await reconcile_once(db_path, probe=probe, max_attempts=3, window_s=180)
    assert ssh.power_calls() == [] and _port_posts(fake) == []
    rows = await _rows(db_path)
    assert {k: v["status"] for k, v in rows.items()} == {
        "mcu-solenoid": availability.STATUS_AVAILABLE,
        "mcu-bridge": availability.STATUS_AVAILABLE,
    }
    async with get_db(db_path) as db:
        cur = await db.execute(
            "SELECT entity_id, detail_json FROM audit_log WHERE event='availability.healed'"
        )
        audit = {r["entity_id"]: json.loads(r["detail_json"]) for r in await cur.fetchall()}
    assert audit == {"mcu-solenoid": {"reason": PRESENT}, "mcu-bridge": {"reason": PRESENT}}


# --------------------------------------------------------------------------- #
# topology round-trip of force_power_probe
# --------------------------------------------------------------------------- #

TOKEN = "test-token-for-ci"
TOPO = """\
hosts:
  - id: rpi-a
    addr: 10.0.0.1
devices:
  - id: flaky-hub-dut
    host_id: rpi-a
    kind: microcontroller
    solenoid_channel: 3
    force_power_probe: true
  - id: plain-dut
    host_id: rpi-a
    kind: microcontroller
    force_power_probe: false
"""


async def test_force_power_probe_seeds_exports_and_has_no_drift(tmp_path) -> None:
    topo = tmp_path / "topology.yaml"
    topo.write_text(TOPO)
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    await seed_topology(db_path, str(topo))
    rows = await _rows(db_path)
    assert rows["flaky-hub-dut"]["force_power_probe"] == 1
    assert rows["plain-dut"]["force_power_probe"] == 0
    exported = {d["id"]: d for d in (await build_export_dict(db_path))["devices"]}
    assert exported["flaky-hub-dut"]["force_power_probe"] is True
    assert "force_power_probe" not in exported["plain-dut"]
    assert (await topology_drift(db_path, str(topo)))["items"] == []
    # A DB-only change shows as drift (a restart would revert it).
    async with get_db(db_path) as db:
        await db.execute("UPDATE devices SET force_power_probe=1 WHERE id='plain-dut'")
        await db.commit()
    drift = await topology_drift(db_path, str(topo))
    assert [(i["id"], set(i["fields"])) for i in drift["items"]] == [
        ("plain-dut", {"force_power_probe"})
    ]


async def test_force_power_probe_round_trips_via_patch_and_topology_save(tmp_path) -> None:
    from hil_controller.hosts.registry import RealHostRegistry
    from hil_controller.main import create_app

    topo = tmp_path / "topology.yaml"
    topo.write_text(TOPO)
    db_path = str(tmp_path / "save.db")
    await init_db(db_path)
    await seed_topology(db_path, str(topo))
    os.environ["HIL_DB_PATH"] = db_path
    app = create_app(db_path=db_path, topology_file="")
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with app.router.lifespan_context(app):
        app.state.topology_file = str(topo)
        app.state.host_registry = RealHostRegistry(topology_file=str(topo), db_path=db_path)
        app.state.host_registry.load()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=headers
        ) as c:
            r = await c.patch("/v1/devices/plain-dut", json={"force_power_probe": True})
            assert r.status_code == 200 and r.json()["force_power_probe"] is True
            r = await c.patch("/v1/devices/flaky-hub-dut", json={"force_power_probe": None})
            assert r.status_code == 200 and r.json()["force_power_probe"] is False
            saved = (await c.post("/v1/topology/save")).json()
            assert saved["written"] is True
            drift = (await c.get("/v1/topology/drift")).json()
    assert drift["summary"]["reverted_on_restart"] == 0
    devices = {d["id"]: d for d in yaml.safe_load(Path(topo).read_text())["devices"]}
    assert devices["plain-dut"].get("force_power_probe") is True
    assert not devices["flaky-hub-dut"].get("force_power_probe")
    # The saved file reseeds a fresh DB to the same flags.
    fresh = str(tmp_path / "fresh.db")
    await init_db(fresh)
    await seed_topology(fresh, str(topo))
    rows = await _rows(fresh)
    assert rows["plain-dut"]["force_power_probe"] == 1
    assert rows["flaky-hub-dut"]["force_power_probe"] == 0



# --------------------------------------------------------------------------- #
# powered but no tty node (bootloader / crashed firmware) -> not switched
# --------------------------------------------------------------------------- #

BUSID = "1-1.2"
SYSFS = f"/sys/bus/usb/devices/{BUSID}"


class NoTtyTransport(RecordingTransport):
    """Board powered and enumerated (sysfs busid present) but with no tty node,
    e.g. a UF2/BOOTSEL bootloader or crashed firmware."""

    async def exec(self, argv: list[str], **kw: Any) -> Any:
        res = await super().exec(argv, **kw)
        if argv[:2] == ["test", "-e"] and argv[2] != SYSFS:
            res.exit_status = 1  # the tty never shows up
        return res


class FailingTestTransport(RecordingTransport):
    """``test -e`` fails at the transport (SSH drop / timeout) or with an odd exit."""

    def __init__(self, *, powered: bool, exit_status: int | None = None) -> None:
        super().__init__(powered=powered)
        self.exit_status = exit_status

    async def exec(self, argv: list[str], **kw: Any) -> Any:
        if argv[:2] == ["test", "-e"]:
            self.calls.append(" ".join(argv))
            if self.exit_status is None:
                raise ConnectionResetError("ssh connection lost")
            res = await super().exec(["true"])
            res.exit_status = self.exit_status
            return res
        return await super().exec(argv, **kw)


def _solenoid_with_busid() -> dict[str, Any]:
    return dict(_solenoid_device(), hub_port_path=BUSID)


async def test_enumerated_without_tty_is_unhealthy_and_not_switched(no_sleep) -> None:
    ssh = NoTtyTransport(powered=True)  # powered by hand, sitting in its bootloader
    present, reason = await host_recovery.probe_device_presence(
        _solenoid_with_busid(), _registry(ssh, FakeBridge())
    )
    assert present is False
    assert reason is not None
    assert f"USB device {BUSID} enumerated" in reason
    assert "not switched" in reason
    assert ssh.power_calls() == []
    assert ssh.powered is True  # left on
    assert f"test -e {SYSFS}" in ssh.calls


async def test_absent_tty_and_absent_usb_device_still_gets_the_power_probe(no_sleep) -> None:
    ssh = RecordingTransport(powered=False)
    present, reason = await host_recovery.probe_device_presence(
        _solenoid_with_busid(), _registry(ssh, FakeBridge())
    )
    assert (present, reason) == (True, None)
    assert ssh.power_calls() == ON_OFF
    assert f"test -e {SYSFS}" in ssh.calls


async def test_reconcile_keeps_enumerated_without_tty_unavailable_without_power(
    tmp_path, no_sleep
) -> None:
    db_path = str(tmp_path / "r.db")
    await _seed(db_path, [_solenoid_with_busid()])
    ssh = NoTtyTransport(powered=True)
    probe = host_recovery.make_presence_probe(db_path, _registry(ssh, FakeBridge()))
    await reconcile_once(db_path, probe=probe, max_attempts=3, window_s=180)
    assert ssh.power_calls() == []
    row = (await _rows(db_path))["mcu-solenoid"]
    assert row["status"] == availability.STATUS_UNAVAILABLE
    assert f"USB device {BUSID} enumerated" in row["unavailable_reason"]


async def test_pre_check_transport_error_is_not_absence(no_sleep) -> None:
    for exit_status in (None, 255):
        ssh = FailingTestTransport(powered=True, exit_status=exit_status)
        present, reason = await host_recovery.probe_device_presence(
            _solenoid_with_busid(), _registry(ssh, FakeBridge())
        )
        assert present is False
        assert reason is not None and "pre-check failed" in reason
        assert "not switched" in reason
        assert ssh.power_calls() == []
        assert ssh.powered is True


async def test_bridge_pre_check_error_switches_nothing(no_sleep) -> None:
    fake = _off_bridge()
    fake.fail_status = 500  # bridge answers, but every request errors
    present, reason = await host_recovery.probe_device_presence(
        _bridge_device(), _registry(RecordingTransport(powered=False), fake)
    )
    assert present is False
    assert reason is not None and "pre-check failed" in reason
    assert _port_posts(fake) == []


async def test_bridge_pre_check_error_with_readable_hub_switches_nothing(no_sleep) -> None:
    """A-23: only the per-device lookup fails; the hub listing still works and
    reads the port OFF. A failed pre-check must still switch nothing."""
    fake = _off_bridge()
    fake.fail_paths[("GET", "/api/usb/devices/1-1.1")] = 500
    present, reason = await host_recovery.probe_device_presence(
        _bridge_device(), _registry(RecordingTransport(powered=False), fake)
    )
    assert present is False
    assert reason is not None and "pre-check failed" in reason
    assert _port_posts(fake) == []
    # the hub listing itself is healthy in this case
    hubs = await fake.client().hubs()
    assert any(p["path"] == "1-1.1" and p["power"] == "off" for h in hubs for p in h["ports"])


# --------------------------------------------------------------------------- #
# present-first dmesg check is scoped to the device's busid
# --------------------------------------------------------------------------- #


class OtherBoardDmesgTransport(RecordingTransport):
    def __init__(self, *, powered: bool, dmesg: str) -> None:
        super().__init__(powered=powered)
        self.dmesg = dmesg

    async def exec(self, argv: list[str], **kw: Any) -> Any:
        res = await super().exec(argv, **kw)
        if "dmesg" in " ".join(argv):
            res.stdout = self.dmesg
        return res


def test_dmesg_line_matching_by_busid() -> None:
    match = host_recovery._dmesg_line_is_for
    assert match("usb 1-1.2: device descriptor read/64, error -71", "1-1.2")
    assert match("usb 1-1-port2: unable to enumerate USB device", "1-1.2")
    assert match("usb usb1-port3: Cannot enable", "1-3")
    assert not match("usb 1-1.2.1: device descriptor read/64, error -71", "1-1.2")
    assert not match("usb 1-1.3: device descriptor read/64, error -71", "1-1.2")
    assert not match("usb 1-1-port3: unable to enumerate USB device", "1-1.2")


async def test_present_device_ignores_old_errors_from_other_boards(no_sleep) -> None:
    ssh = OtherBoardDmesgTransport(
        powered=True, dmesg="usb 1-1.3: device descriptor read/64, error -71\n"
    )
    present, reason = await host_recovery.probe_device_presence(
        _solenoid_with_busid(), _registry(ssh, FakeBridge())
    )
    assert (present, reason) == (True, PRESENT)
    assert ssh.power_calls() == []


async def test_present_device_with_its_own_port_errors_is_unhealthy(no_sleep) -> None:
    ssh = OtherBoardDmesgTransport(
        powered=True, dmesg="usb 1-1-port2: unable to enumerate USB device\n"
    )
    present, reason = await host_recovery.probe_device_presence(
        _solenoid_with_busid(), _registry(ssh, FakeBridge())
    )
    assert present is False
    assert reason is not None and "USB errors" in reason
    assert ssh.power_calls() == []


# --------------------------------------------------------------------------- #
# allow_shared_channel_probe: its own column, topology field and PATCH (A-20)
# --------------------------------------------------------------------------- #
TOPO_SHARED = """\
hosts:
  - id: rpi-a
    addr: 10.0.0.1
devices:
  - id: shared-a
    host_id: rpi-a
    kind: microcontroller
    solenoid_channel: 2
    allow_shared_channel_probe: true
  - id: shared-b
    host_id: rpi-a
    kind: microcontroller
    solenoid_channel: 2
    force_power_probe: true
"""


async def test_allow_shared_channel_probe_seeds_exports_and_has_no_drift(tmp_path) -> None:
    topo = tmp_path / "topology.yaml"
    topo.write_text(TOPO_SHARED)
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    await seed_topology(db_path, str(topo))
    rows = await _rows(db_path)
    assert (rows["shared-a"]["allow_shared_channel_probe"],
            rows["shared-a"]["force_power_probe"]) == (1, 0)
    assert (rows["shared-b"]["allow_shared_channel_probe"],
            rows["shared-b"]["force_power_probe"]) == (0, 1)
    exported = {d["id"]: d for d in (await build_export_dict(db_path))["devices"]}
    assert exported["shared-a"]["allow_shared_channel_probe"] is True
    assert "force_power_probe" not in exported["shared-a"]
    assert "allow_shared_channel_probe" not in exported["shared-b"]
    assert (await topology_drift(db_path, str(topo)))["items"] == []
    async with get_db(db_path) as db:
        await db.execute("UPDATE devices SET allow_shared_channel_probe=1 WHERE id='shared-b'")
        await db.commit()
    drift = await topology_drift(db_path, str(topo))
    assert [(i["id"], set(i["fields"])) for i in drift["items"]] == [
        ("shared-b", {"allow_shared_channel_probe"})
    ]


async def test_allow_shared_channel_probe_patch_is_independent(tmp_path) -> None:
    from hil_controller.hosts.registry import RealHostRegistry
    from hil_controller.main import create_app

    topo = tmp_path / "topology.yaml"
    topo.write_text(TOPO_SHARED)
    db_path = str(tmp_path / "patch.db")
    await init_db(db_path)
    await seed_topology(db_path, str(topo))
    os.environ["HIL_DB_PATH"] = db_path
    app = create_app(db_path=db_path, topology_file="")
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with app.router.lifespan_context(app):
        app.state.topology_file = str(topo)
        app.state.host_registry = RealHostRegistry(topology_file=str(topo), db_path=db_path)
        app.state.host_registry.load()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=headers
        ) as c:
            r = await c.patch("/v1/devices/shared-b", json={"allow_shared_channel_probe": True})
            body = r.json()
            assert r.status_code == 200
            assert body["allow_shared_channel_probe"] is True and body["force_power_probe"] is True
            r = await c.patch("/v1/devices/shared-b", json={"force_power_probe": None})
            body = r.json()
            assert body["allow_shared_channel_probe"] is True and body["force_power_probe"] is False
            r = await c.patch("/v1/devices/shared-a", json={"allow_shared_channel_probe": None})
            assert r.json()["allow_shared_channel_probe"] is False


#: dwc_otg controller storm line: names no USB device, so it is host-wide (A-21).
FSM_STORM = (
    "[  812.345678] WARN::dwc_otg_hcd_handle_hc_fsm:2000: "
    "Timed out waiting for FSM NP transfer to complete on 4\n"
)


def test_dmesg_host_wide_lines_count_for_every_busid() -> None:
    counts = host_recovery._dmesg_line_counts_for
    assert counts(FSM_STORM.strip(), "1-1.2")
    assert counts("xhci_hcd 0000:01:00.0: HC died; cleaning up", "1-1.2")
    assert counts("usb 1-1.2: device descriptor read/64, error -71", "1-1.2")
    assert not counts("usb 1-1.3: device descriptor read/64, error -71", "1-1.2")
    assert not counts("usb usb1-port3: Cannot enable. Maybe the USB cable is bad?", "1-1.2")
    assert not counts("hub 1-1.4:1.0: hub_ext_port_status failed, error -71", "1-1.2")
    assert not counts("cdc_acm 1-1.3:1.0: urb 1 failed submission, error -71", "1-1.2")


async def test_present_device_on_storming_host_is_unhealthy(no_sleep) -> None:
    """A-21: a host-wide controller error (no busid) marks a present device
    unhealthy, while another board's per-device error (above) does not."""
    ssh = OtherBoardDmesgTransport(powered=True, dmesg=FSM_STORM)
    present, reason = await host_recovery.probe_device_presence(
        _solenoid_with_busid(), _registry(ssh, FakeBridge())
    )
    assert present is False
    assert reason is not None and "USB errors" in reason
    assert ssh.power_calls() == []


async def test_dmesg_count_with_busid_mixes_own_and_host_wide_lines() -> None:
    ssh = OtherBoardDmesgTransport(
        powered=True,
        dmesg=FSM_STORM
        + "usb 1-1.3: device descriptor read/64, error -71\n"
        + "usb 1-1.2: device descriptor read/64, error -32\n",
    )
    assert await host_recovery.dmesg_usb_error_count(ssh, busid="1-1.2") == 2
    assert await host_recovery.dmesg_usb_error_count(ssh) == 3


class _DmesgOnly:
    """Returns a fixed stdout for the dmesg command (uptime line included)."""

    def __init__(self, stdout: str) -> None:
        self.stdout = stdout
        self.cmds: list[Any] = []

    async def exec(self, argv: list[str], **_kw: Any) -> Any:
        from types import SimpleNamespace

        self.cmds.append(argv)
        return SimpleNamespace(exit_status=0, stdout=self.stdout, stderr="")


async def test_dmesg_count_ignores_errors_older_than_the_window() -> None:
    """Review follow-up (#62): an old host-wide FSM line no longer counts once
    it is outside the time window; a recent one still does."""
    old = "[  100.000000] dwc_otg 3f980000.usb: Timed out waiting for FSM\n"
    new = "[ 4990.000000] usb 1-1.2: device descriptor read/64, error -71\n"
    ssh = _DmesgOnly("uptime=5000.00\n" + old + new)
    assert await host_recovery.dmesg_usb_error_count(ssh, busid="1-1.2") == 1
    assert await host_recovery.dmesg_usb_error_count(ssh) == 1
    # window_s=None keeps the old untimed tail
    assert await host_recovery.dmesg_usb_error_count(ssh, window_s=None) == 2
    assert "/proc/uptime" in ssh.cmds[0][-1]


async def test_dmesg_count_without_uptime_or_timestamps_is_untimed() -> None:
    """No readable uptime, or lines without a timestamp: nothing is filtered."""
    lines = (
        "[  100.000000] dwc_otg 3f980000.usb: Timed out waiting for FSM\n"
        "usb 1-1.2: device descriptor read/64, error -71\n"
    )
    assert await host_recovery.dmesg_usb_error_count(_DmesgOnly("uptime=\n" + lines)) == 2
    no_ts = "uptime=5000.0\nusb 1-1.2: device descriptor read/64, error -71\n"
    assert await host_recovery.dmesg_usb_error_count(_DmesgOnly(no_ts)) == 1
