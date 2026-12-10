"""Leftovers from the #45 wedge-evidence review (A-35).

- (7) a device on another power backend (um-hub, bridge port, ...) is not an
  always-on peer: idle-off is not wedge evidence;
- (8) neither is a device under an active lease;
- (11) a uhubctl hub that first enumerates in the last allowed cascade pass
  gets one more pass for its ports;
- (12) a DUT-lost (or power-ineffective) flag survives a host wedge sweep and
  the recovery that follows;
- learn-usb never switches a protected device or a hub-feed channel, whatever
  hub object it was built with;
- device-keyed web bench actions re-check ``protected_usb_paths``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from hil_controller import host_recovery as hr
from hil_controller.db.connection import get_db, init_db
from tests.test_hub_feed_and_wedge import HostSim, no_sleep  # noqa: F401 (fixture)

HOST = "rpi-hil003"


async def _db(tmp_path, devices: list[dict[str, Any]], **host: Any) -> str:
    db_path = str(tmp_path / "w.db")
    await init_db(db_path)
    async with get_db(db_path) as db:
        await db.execute(
            "INSERT INTO hosts (id, status, hub_feed_channels_json, protected_usb_paths_json) "
            "VALUES (?, 'available', ?, ?)",
            (HOST, json.dumps(host.get("feeds", [])), json.dumps(host.get("protected", []))),
        )
        for d in devices:
            cols = ["id", "host_id", "kind", "status", *[k for k in d if k not in ("id",)]]
            vals = [d["id"], HOST, "microcontroller", d.get("status", "available"),
                    *[d[k] for k in d if k not in ("id",)]]
            if "status" in d:
                cols.remove("status")
                vals.pop(3)
            await db.execute(
                f"INSERT INTO devices ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                vals,
            )
        await db.commit()
    return db_path


def _peer(dev_id: str, port: str, **kw: Any) -> dict[str, Any]:
    return {"id": dev_id, "serial_port": f"/dev/serial/by-path/{dev_id}",
            "hub_port_path": port, **kw}


# --------------------------------------------------------------------------- #
# (7) + (8) always_on_peers
# --------------------------------------------------------------------------- #
async def test_always_on_peers_skip_other_power_backends_and_leased_devices(tmp_path) -> None:
    db_path = await _db(tmp_path, [
        _peer("plain", "1-1.2"),
        _peer("um-hub-dut", "1-1.3", power_control="um-hub"),
        _peer("bridge-dut", "1-1.4", power_control="bridge-port"),
        _peer("future-dut", "1-1.5", power_control="some-new-backend"),
        _peer("leased", "1-1.6"),
        _peer("released", "1-1.7"),
    ])
    async with get_db(db_path) as db:
        await db.execute(
            "INSERT INTO device_leases (device_id, job_id, kind, acquired_at) "
            "VALUES ('leased', 'job-1', 'exclusive_device', '2026-12-10T00:00:00Z')"
        )
        await db.execute(
            "INSERT INTO device_leases (device_id, job_id, kind, acquired_at, released_at) "
            "VALUES ('released', 'job-0', 'exclusive_device', '2026-12-09T00:00:00Z', "
            "'2026-12-09T01:00:00Z')"
        )
        await db.commit()
    peers = dict(await hr.always_on_peers(db_path, HOST))
    assert sorted(peers) == [
        "/dev/serial/by-path/plain", "/dev/serial/by-path/released",
    ]


# --------------------------------------------------------------------------- #
# (11) cascade: one more pass for a uhubctl hub seen in the last pass
# --------------------------------------------------------------------------- #
async def test_cascade_gives_a_late_uhubctl_hub_one_more_pass(no_sleep) -> None:  # noqa: F811
    t0 = {"usb1", "1-1"}
    t1 = t0 | {"1-1.1"}
    t2 = t1 | {"1-1.1.2"}
    t3 = t2 | {"1-1.1.1"}  # the uhubctl hub first shows in the last allowed pass
    host = HostSim(tree_by_pass=[t0, t1, t2, t3, t3])
    snaps = await hr.cascade_power_up(
        host, channels=[1], uhubctl=[{"hub": "1-1.1.1", "ports": [1]}],
        min_passes=2, max_passes=3,
    )
    assert len(snaps) == 4
    assert "sudo -n uhubctl -l 1-1.1.1 -p 1 -a on" in host.calls


async def test_cascade_without_a_late_hub_still_caps_at_max_passes(no_sleep) -> None:  # noqa: F811
    trees = [{"usb1", f"1-1.{i}"} for i in range(10)]
    host = HostSim(tree_by_pass=trees)
    snaps = await hr.cascade_power_up(
        host, channels=[1], uhubctl=[{"hub": "9-9", "ports": [1]}], min_passes=2, max_passes=3,
    )
    assert len(snaps) == 3


# --------------------------------------------------------------------------- #
# (12) a per-board flag survives a wedge sweep + recovery
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("mark", ["lost", "ineffective"])
async def test_device_flag_survives_wedge_and_recovery(tmp_path, mark: str) -> None:
    db_path = await _db(tmp_path, [{"id": "metro"}, {"id": "qtpy"}])
    if mark == "lost":
        reason = await hr.mark_device_lost(db_path, "metro", "erased")
    else:
        reason = await hr.mark_device_power_ineffective(db_path, "metro", "still enumerated")
    await hr.mark_host_wedged(db_path, HOST, "dwc_otg storm")
    await hr.clear_host_recovered(db_path, HOST)
    async with get_db(db_path) as db:
        cur = await db.execute("SELECT id, status, unavailable_reason FROM devices")
        rows = {r["id"]: dict(r) for r in await cur.fetchall()}
    assert rows["metro"]["status"] == "unavailable"
    assert rows["metro"]["unavailable_reason"] == reason
    assert rows["qtpy"]["status"] == "available"


# --------------------------------------------------------------------------- #
# learn-usb refuses protected devices and hub-feed channels
# --------------------------------------------------------------------------- #
class _RecordingHub:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def port_on(self, ch: int) -> None:
        self.calls.append(f"on {ch}")

    async def port_off(self, ch: int) -> None:
        self.calls.append(f"off {ch}")


@pytest.mark.parametrize(
    ("host_kw", "device", "match"),
    [
        ({"feeds": [0]}, {"id": "on-feed", "solenoid_channel": 0, "hub_port_path": "1-1.1.2"},
         "feeds a whole hub"),
        ({"protected": ["1-1.1.1.1"]},
         {"id": "smart-hub", "solenoid_channel": 4, "hub_port_path": "1-1.1.1.1"},
         "protected USB path"),
    ],
)
async def test_learn_usb_refuses_before_any_lease_or_power(
    tmp_path, host_kw: dict, device: dict, match: str
) -> None:
    from hil_controller.adapters.usb_fingerprint import FingerprintError, UsbFingerprintAdapter

    db_path = await _db(tmp_path, [device], **host_kw)
    hub = _RecordingHub()
    adapter = UsbFingerprintAdapter(db_path=db_path, hub=hub, scan_fn=lambda: [])
    with pytest.raises(FingerprintError, match=match):
        await adapter.learn(device_id=device["id"], job_id=None)
    assert hub.calls == []
    async with get_db(db_path) as db:
        n = await (await db.execute("SELECT COUNT(*) AS n FROM device_leases")).fetchone()
    assert n["n"] == 0


# --------------------------------------------------------------------------- #
# web bench actions re-check protected_usb_paths
# --------------------------------------------------------------------------- #
async def test_protected_device_panel(tmp_path) -> None:
    from hil_controller.web.router import _protected_device_panel

    db_path = await _db(tmp_path, [
        {"id": "smart-hub", "solenoid_channel": 4, "hub_port_path": "1-1.1.1.1"},
        {"id": "dut", "solenoid_channel": 5, "hub_port_path": "1-1.1.2"},
    ], protected=["1-1.1.1.1"])
    async with get_db(db_path) as db:
        cur = await db.execute("SELECT * FROM devices")
        rows = {r["id"]: dict(r) for r in await cur.fetchall()}
    panel = await _protected_device_panel(db_path, rows["smart-hub"])
    assert panel is not None and b"Protected USB path" in panel.body
    assert await _protected_device_panel(db_path, rows["dut"]) is None
