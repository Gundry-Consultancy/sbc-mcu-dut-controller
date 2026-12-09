"""WO-1: availability-reconciler power switching is on by default, with an opt-out.

``HIL_AVAIL_ACTIVE_PROBE`` (``Settings.avail_active_probe``) defaults to on.
On (default): the active validation runs (solenoid on -> check -> off; a bridge
port is restored to its observed prior state, and a port whose state can't be
read is never switched). Off (opt-out): a reconcile pass over a solenoid device
and a ``power_control: bridge-port`` device issues zero power commands (no
``turn_on.sh`` / ``turn_off.sh``, no ``POST /api/ports/...``) and records a
passive reason.
"""

from __future__ import annotations

import functools
from types import SimpleNamespace
from typing import Any

import pytest

from hil_controller import availability, host_recovery
from hil_controller.availability_reconciler import reconcile_once
from hil_controller.config import Settings
from hil_controller.db.connection import get_db, init_db
from tests.fake_esp_bridge import FakeBridge

NODE = "/dev/serial/by-path/platform-usb-0:1.2:1.0"


class _R:
    def __init__(self, status: int = 0, out: str = "") -> None:
        self.exit_status = status
        self.stdout = out
        self.stderr = ""


class RecordingTransport:
    """SSH-host stand-in: records every argv; the by-path node is present iff ``powered``."""

    def __init__(self, *, powered: bool) -> None:
        self.powered = powered
        self.calls: list[str] = []

    async def exec(self, argv: list[str], **_kw: Any) -> _R:
        joined = " ".join(argv)
        self.calls.append(joined)
        if "turn_on.sh" in joined:
            self.powered = True
            return _R(0)
        if "turn_off.sh" in joined:
            self.powered = False
            return _R(0)
        if argv[:2] == ["test", "-e"]:
            return _R(0 if self.powered else 1)
        if "dmesg" in joined:
            return _R(0, "")
        return _R(0)

    def power_calls(self) -> list[str]:
        return [c for c in self.calls if "turn_on" in c or "turn_off" in c or "all_o" in c]


def _solenoid_device() -> dict[str, Any]:
    return {
        "id": "mcu-solenoid",
        "host_id": "rpi-hil003",
        "kind": "microcontroller",
        "solenoid_channel": 4,
        "serial_port": NODE,
    }


def _bridge_device() -> dict[str, Any]:
    return {
        "id": "mcu-bridge",
        "host_id": "bridge-s31",
        "kind": "microcontroller",
        "hub_port_path": "1-1.1",
        "power_control": "bridge-port",
    }


@pytest.fixture
def no_sleep(monkeypatch):
    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(host_recovery.asyncio, "sleep", _instant)
    import hil_controller.adapters.esp_usbip_bridge as eub

    monkeypatch.setattr(eub.asyncio, "sleep", _instant)


def _registry(ssh: RecordingTransport, bridge: FakeBridge):
    hosts = {"rpi-hil003": ssh, "bridge-s31": SimpleNamespace(bridge=bridge.client())}

    def transport_for(host_id: str) -> Any:
        return hosts[host_id]

    return transport_for


def _port_posts(bridge: FakeBridge) -> list[str]:
    return [p for p, _ in bridge.posts() if p.startswith("/api/ports/")]


# --------------------------------------------------------------------------- #


def test_active_probe_defaults_on_with_opt_out(monkeypatch) -> None:
    monkeypatch.delenv("HIL_AVAIL_ACTIVE_PROBE", raising=False)
    assert Settings(_env_file=None).avail_active_probe is True
    monkeypatch.setenv("HIL_AVAIL_ACTIVE_PROBE", "false")
    assert Settings(_env_file=None).avail_active_probe is False
    monkeypatch.setenv("HIL_AVAIL_ACTIVE_PROBE", "0")
    assert Settings(_env_file=None).avail_active_probe is False


async def test_probe_opted_out_never_switches_solenoid(no_sleep) -> None:
    ssh = RecordingTransport(powered=False)  # idle-off under on-demand power
    present, reason = await host_recovery.probe_device_presence(
        _solenoid_device(), _registry(ssh, FakeBridge()), active_power=False
    )
    assert present is False
    assert ssh.power_calls() == []
    assert reason is not None and "passive probe; power not switched" in reason
    assert "channel 4 left as found" in reason


async def test_probe_opted_out_never_switches_bridge_port(no_sleep) -> None:
    fake = FakeBridge()
    fake._set_power("1-1.1", False)
    fake.calls.clear()
    present, reason = await host_recovery.probe_device_presence(
        _bridge_device(), _registry(RecordingTransport(powered=False), fake), active_power=False
    )
    assert present is False
    assert _port_posts(fake) == []
    assert fake.power["1-1.1"] is False
    assert reason is not None and "passive probe; power not switched" in reason


async def test_probe_opted_out_still_heals_a_powered_device(no_sleep) -> None:
    ssh = RecordingTransport(powered=True)
    fake = FakeBridge()  # port on, device present
    tf = _registry(ssh, fake)
    passive = functools.partial(host_recovery.probe_device_presence, active_power=False)
    assert await passive(_solenoid_device(), tf) == (True, None)
    assert await passive(_bridge_device(), tf) == (True, None)
    assert ssh.power_calls() == [] and _port_posts(fake) == []


async def _seed(db_path: str) -> None:
    await init_db(db_path)
    async with get_db(db_path) as db:
        await db.execute(
            "INSERT INTO hosts (id, status) VALUES ('rpi-hil003','available'), "
            "('bridge-s31','available')"
        )
        for dev in (_solenoid_device(), _bridge_device()):
            await db.execute(
                "INSERT INTO devices (id, host_id, kind, status, unavailable_kind, "
                "unavailable_reason, solenoid_channel, serial_port, hub_port_path, "
                "power_control, retry_attempts) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                (
                    dev["id"],
                    dev["host_id"],
                    dev["kind"],
                    availability.STATUS_UNAVAILABLE,
                    availability.TEMPORARY,
                    "host unreachable",
                    dev.get("solenoid_channel"),
                    dev.get("serial_port"),
                    dev.get("hub_port_path"),
                    dev.get("power_control"),
                ),
            )
        await db.commit()


async def test_reconcile_pass_opted_out_issues_zero_power_commands(tmp_path, no_sleep) -> None:
    db_path = str(tmp_path / "r.db")
    await _seed(db_path)
    ssh = RecordingTransport(powered=False)
    fake = FakeBridge()
    fake._set_power("1-1.1", False)
    fake.calls.clear()
    probe = functools.partial(
        host_recovery.probe_device_presence,
        transport_for=_registry(ssh, fake),
        active_power=False,
    )
    await reconcile_once(db_path, probe=probe, max_attempts=3, window_s=180)
    assert ssh.power_calls() == []
    assert _port_posts(fake) == []
    async with get_db(db_path) as db:
        rows = {
            r["id"]: dict(r)
            for r in await (
                await db.execute("SELECT id, status, unavailable_reason FROM devices")
            ).fetchall()
        }
    for dev_id in ("mcu-solenoid", "mcu-bridge"):
        assert rows[dev_id]["status"] == availability.STATUS_UNAVAILABLE
        assert "passive probe" in rows[dev_id]["unavailable_reason"]


async def test_active_probe_switches_solenoid_on_then_off(no_sleep) -> None:
    ssh = RecordingTransport(powered=False)
    present, _ = await host_recovery.probe_device_presence(
        _solenoid_device(), _registry(ssh, FakeBridge()), active_power=True
    )
    assert present is True
    assert ssh.power_calls() == ["bash -lc ~/turn_on.sh 4", "bash -lc ~/turn_off.sh 4"]
    assert ssh.powered is False


async def test_active_probe_restores_bridge_port_that_was_off(no_sleep) -> None:
    fake = FakeBridge()
    fake._set_power("1-1.1", False)
    fake.calls.clear()
    present, _ = await host_recovery.probe_device_presence(
        _bridge_device(), _registry(RecordingTransport(powered=False), fake), active_power=True
    )
    assert present is True
    assert _port_posts(fake) == ["/api/ports/1-1.1/on", "/api/ports/1-1.1/off"]
    assert fake.power["1-1.1"] is False


async def test_active_probe_leaves_bridge_port_that_was_on(no_sleep) -> None:
    fake = FakeBridge()  # port already on (a job or an operator powered it)
    present, _ = await host_recovery.probe_device_presence(
        _bridge_device(), _registry(RecordingTransport(powered=False), fake), active_power=True
    )
    assert present is True
    assert _port_posts(fake) == []
    assert fake.power["1-1.1"] is True


async def test_reconcile_pass_default_heals_idle_off_devices(tmp_path, no_sleep) -> None:
    """Default (active) keeps today's behaviour: idle-off DUTs are powered, proven, put back."""
    db_path = str(tmp_path / "r.db")
    await _seed(db_path)
    ssh = RecordingTransport(powered=False)
    fake = FakeBridge()
    fake._set_power("1-1.1", False)
    fake.calls.clear()
    probe = functools.partial(
        host_recovery.probe_device_presence, transport_for=_registry(ssh, fake)
    )
    await reconcile_once(db_path, probe=probe, max_attempts=3, window_s=180)
    assert ssh.power_calls() == ["bash -lc ~/turn_on.sh 4", "bash -lc ~/turn_off.sh 4"]
    assert _port_posts(fake) == ["/api/ports/1-1.1/on", "/api/ports/1-1.1/off"]
    assert ssh.powered is False and fake.power["1-1.1"] is False
    async with get_db(db_path) as db:
        rows = {
            r["id"]: r["status"]
            for r in await (await db.execute("SELECT id, status FROM devices")).fetchall()
        }
    assert rows == {
        "mcu-solenoid": availability.STATUS_AVAILABLE,
        "mcu-bridge": availability.STATUS_AVAILABLE,
    }


async def test_active_probe_never_switches_bridge_port_of_unknown_state(
    no_sleep, monkeypatch
) -> None:
    """hubs() fails -> prior port state unknown -> observe only, never switch it."""
    from hil_controller.adapters.esp_usbip_bridge import EspBridgeError

    fake = FakeBridge()  # port is really ON with the DUT running
    client = fake.client()

    async def _hubs_down() -> list:
        raise EspBridgeError("hubs listing unavailable")

    monkeypatch.setattr(client, "hubs", _hubs_down)
    tf = {"bridge-s31": SimpleNamespace(bridge=client)}.__getitem__
    present, _ = await host_recovery.probe_device_presence(_bridge_device(), tf, active_power=True)
    assert present is True
    assert _port_posts(fake) == []
    assert fake.power["1-1.1"] is True  # not switched off

    # Absent device, still unknown state: still no power calls.
    fake.devices.pop("1-1.1")
    present, reason = await host_recovery.probe_device_presence(
        _bridge_device(), tf, active_power=True
    )
    assert present is False and reason is not None
    assert _port_posts(fake) == []
    assert fake.power["1-1.1"] is True


async def test_active_probe_never_switches_bridge_port_missing_from_listing(no_sleep) -> None:
    """The hub listing doesn't show the busid -> unknown state -> no power calls."""
    fake = FakeBridge()
    device = dict(_bridge_device(), hub_port_path="1-1.9")  # not a port the bridge lists
    present, _ = await host_recovery.probe_device_presence(
        device, _registry(RecordingTransport(powered=False), fake), active_power=True
    )
    assert present is False
    assert _port_posts(fake) == []
