"""Tests for UsbFingerprintAdapter — active depower+repower VID/PID capture."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from pathlib import Path

import aiosqlite
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

_TOPOLOGY = """
hosts:
  - id: hub-a
    role: microcontroller-fleet
    addr: 127.0.0.10
    transport: fake
    ssh_user: pi
    ssh_key_path: /tmp/k
    capabilities: [usbip-server, power-control]

devices:
  - id: dev1
    host_id: hub-a
    kind: microcontroller
    pool: public
    status: available
    hub_port_path: "1-1.1.3"
    solenoid_channel: 3
    hub_host_id: hub-a
  - id: no-hub
    host_id: hub-a
    kind: microcontroller
    pool: public
    status: available
"""


@pytest_asyncio.fixture
async def app(tmp_path: Path):
    db_file = str(tmp_path / "fp.db")
    topo = tmp_path / "t.yaml"
    topo.write_text(_TOPOLOGY)
    os.environ["HIL_DB_PATH"] = db_file
    from hil_controller.main import create_app

    a = create_app(db_path=db_file, topology_file=str(topo))
    async with a.router.lifespan_context(a):
        a.state._test_db = db_file
        yield a


@pytest_asyncio.fixture
async def client(app) -> AsyncGenerator[AsyncClient, None]:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer test-token-for-ci"},
    ) as ac:
        yield ac


_RUNTIME = {"busid": "1-1.1.3", "vid": "239a", "pid": "8053", "description": "WipperSnapper"}
_UF2 = {"busid": "1-1.1.3", "vid": "239a", "pid": "0035", "description": "UF2"}


class FakeHub:
    """A solenoid hub + ``usbip list`` with shared power state.

    Each ``port_on`` brings up the next entry of *appearances* (the last one
    repeats); ``port_off`` drops the port when that OFF is effective
    (*effective*: one flag per OFF, the last one repeats). ``scan`` lists the
    port only while it is powered. Calls are recorded for ordering asserts.
    """

    def __init__(
        self, appearances: list[list[dict]], *, effective: list[bool] | None = None
    ) -> None:
        self._appearances = list(appearances) or [[]]
        self._effective = list(effective or [True])
        self._current = self._appearances[0]
        self.powered = True
        self.offs = 0
        self.calls: list[str] = []

    async def port_on(self, ch: int):
        self.calls.append(f"port_on:{ch}")
        if not self.powered:
            self._current = self._appearances[0]
            if len(self._appearances) > 1:
                self._appearances.pop(0)
        self.powered = True

    async def port_off(self, ch: int, **kw):
        self.calls.append(f"port_off:{ch}")
        eff = self._effective[min(self.offs, len(self._effective) - 1)]
        self.offs += 1
        if eff:
            self.powered = False

    def scan(self) -> list[dict]:
        self.calls.append("scan")
        return list(self._current) if self.powered else []


# -- adapter logic --------------------------------------------------------


@pytest.mark.asyncio
async def test_fingerprint_captures_runtime_id(app):
    from hil_controller.adapters.usb_fingerprint import UsbFingerprintAdapter

    fake_hub = FakeHub(appearances=[[_RUNTIME]])
    adapter = UsbFingerprintAdapter(
        db_path=app.state._test_db,
        hub=fake_hub,
        scan_fn=fake_hub.scan,
        settle_s=0,
    )
    rows = await adapter.learn(device_id="dev1", job_id="learn-1")

    assert len(rows) == 1
    assert rows[0]["vid"] == "239a"
    assert rows[0]["pid"] == "8053"
    assert rows[0]["source"] == "learn-job"
    # ordering: own channel OFF -> verified empty -> port_on -> scan capture;
    # never a bulk all_off (that would cut every other DUT on the host)
    assert fake_hub.calls[0] == "port_off:3"
    assert "port_on:3" in fake_hub.calls
    assert not any(c.startswith("all_off") for c in fake_hub.calls)


@pytest.mark.asyncio
async def test_fingerprint_classifies_bootloader_vs_runtime(app):
    """With include_reset_cycle, two distinct VIDs/PIDs get role tags."""
    from hil_controller.adapters.usb_fingerprint import UsbFingerprintAdapter

    # first power-on: the UF2 bootloader; after the reset cycle: the runtime
    fake_hub = FakeHub(appearances=[[_UF2], [_RUNTIME]])
    adapter = UsbFingerprintAdapter(
        db_path=app.state._test_db,
        hub=fake_hub,
        scan_fn=fake_hub.scan,
        settle_s=0,
        reset_settle_s=0,
    )
    rows = await adapter.learn(device_id="dev1", job_id="learn-2", include_reset_cycle=True)

    roles = {r["pid"]: r["role"] for r in rows}
    assert roles.get("0035") == "bootloader"
    assert roles.get("8053") == "runtime"


@pytest.mark.asyncio
async def test_fingerprint_fails_when_the_off_left_the_port_up(app):
    """The solenoid did nothing: the port is still listed after the OFF, so the
    learn fails as power_control_ineffective (and the channel is pressed back ON)
    instead of recording a 'fresh' appearance that never happened."""
    from hil_controller.adapters.usb_fingerprint import (
        FingerprintError,
        UsbFingerprintAdapter,
    )

    fake_hub = FakeHub(appearances=[[_UF2]], effective=[False])
    adapter = UsbFingerprintAdapter(
        db_path=app.state._test_db, hub=fake_hub, scan_fn=fake_hub.scan, settle_s=0
    )
    with pytest.raises(FingerprintError, match="power-off had no effect on dev1 at 1-1.1.3"):
        await adapter.learn(device_id="dev1", job_id="learn-noop")
    assert fake_hub.calls[0] == "port_off:3"
    assert fake_hub.calls[-1] == "port_on:3"  # restored to the known-ON state


@pytest.mark.asyncio
async def test_fingerprint_blip_is_not_a_verified_off(app):
    """The port leaves the scan for one poll and comes back: not "off"."""
    from hil_controller.adapters.usb_fingerprint import (
        FingerprintError,
        UsbFingerprintAdapter,
    )

    class _Blip(FakeHub):
        def __init__(self) -> None:
            super().__init__(appearances=[[_UF2]], effective=[False])
            self.n = 0

        def scan(self) -> list[dict]:
            self.n += 1
            return [] if self.n == 2 else super().scan()

    fake_hub = _Blip()
    adapter = UsbFingerprintAdapter(
        db_path=app.state._test_db, hub=fake_hub, scan_fn=fake_hub.scan, settle_s=0
    )
    with pytest.raises(FingerprintError, match="power_control_ineffective"):
        await adapter.learn(device_id="dev1", job_id="learn-blip")


@pytest.mark.asyncio
async def test_fingerprint_fails_when_reset_cycle_off_had_no_effect(app):
    from hil_controller.adapters.usb_fingerprint import (
        FingerprintError,
        UsbFingerprintAdapter,
    )

    fake_hub = FakeHub(appearances=[[_UF2]], effective=[True, False])
    adapter = UsbFingerprintAdapter(
        db_path=app.state._test_db,
        hub=fake_hub,
        scan_fn=fake_hub.scan,
        settle_s=0,
        reset_settle_s=0,
    )
    with pytest.raises(FingerprintError, match="power_control_ineffective"):
        await adapter.learn(device_id="dev1", job_id="learn-noop2", include_reset_cycle=True)
    assert fake_hub.calls.count("port_off:3") == 2
    assert fake_hub.calls[-1] == "port_on:3"


@pytest.mark.asyncio
async def test_fingerprint_tolerates_no_power_drop_when_not_required(app):
    from hil_controller.adapters.usb_fingerprint import UsbFingerprintAdapter

    fake_hub = FakeHub(appearances=[[_UF2]], effective=[False])
    adapter = UsbFingerprintAdapter(
        db_path=app.state._test_db,
        hub=fake_hub,
        scan_fn=fake_hub.scan,
        settle_s=0,
        require_power_drop=False,
    )
    rows = await adapter.learn(device_id="dev1", job_id="learn-tolerant")
    assert [r["pid"] for r in rows] == ["0035"]


@pytest.mark.asyncio
async def test_fingerprint_honours_the_device_require_power_drop(app):
    import aiosqlite as _sql

    from hil_controller.adapters.usb_fingerprint import UsbFingerprintAdapter

    async with _sql.connect(app.state._test_db) as db:
        await db.execute("UPDATE devices SET require_power_drop=0 WHERE id='dev1'")
        await db.commit()
    fake_hub = FakeHub(appearances=[[_UF2]], effective=[False])
    adapter = UsbFingerprintAdapter(
        db_path=app.state._test_db, hub=fake_hub, scan_fn=fake_hub.scan, settle_s=0
    )
    rows = await adapter.learn(device_id="dev1", job_id="learn-devflag")
    assert [r["pid"] for r in rows] == ["0035"]


@pytest.mark.asyncio
async def test_fingerprint_requires_hub_port_path(app):
    from hil_controller.adapters.usb_fingerprint import (
        FingerprintError,
        UsbFingerprintAdapter,
    )

    fake_hub = FakeHub(appearances=[])
    adapter = UsbFingerprintAdapter(
        db_path=app.state._test_db,
        hub=fake_hub,
        scan_fn=fake_hub.scan,
    )
    with pytest.raises(FingerprintError):
        await adapter.learn(device_id="no-hub", job_id="x")


@pytest.mark.asyncio
async def test_fingerprint_releases_hub_lease_on_error(app):
    """Even if the solenoid blows up, the exclusive_hub lease must be released."""
    from hil_controller.adapters.usb_fingerprint import UsbFingerprintAdapter
    from hil_controller.queue.leases import list_active

    class BrokenHub(FakeHub):
        async def port_off(self, ch: int, **kw):
            raise RuntimeError("solenoid down")

    fake_hub = BrokenHub(appearances=[])
    adapter = UsbFingerprintAdapter(
        db_path=app.state._test_db,
        hub=fake_hub,
        scan_fn=fake_hub.scan,
    )
    with pytest.raises(RuntimeError):
        await adapter.learn(device_id="dev1", job_id="learn-bad")

    leases = await list_active(app.state._test_db)
    assert all(l["job_id"] != "learn-bad" for l in leases)


# -- REST endpoint -------------------------------------------------------


@pytest.mark.asyncio
async def test_learn_usb_endpoint_invokes_adapter(client, monkeypatch):
    """POST /v1/devices/{id}/learn-usb returns the rows captured by the adapter."""
    from hil_controller.api import devices as devices_api

    async def fake_learn(self, *, device_id, job_id=None, include_reset_cycle=False):
        return [
            {
                "id": 99,
                "device_id": device_id,
                "vid": "239a",
                "pid": "8053",
                "role": "runtime",
                "iserial": None,
                "description": "fake",
                "bcd_device": None,
                "first_seen_at": "now",
                "last_seen_at": "now",
                "learned_from_job": job_id,
                "source": "learn-job",
            }
        ]

    from hil_controller.adapters import usb_fingerprint as fp_mod

    monkeypatch.setattr(fp_mod.UsbFingerprintAdapter, "learn", fake_learn)

    r = await client.post("/v1/devices/dev1/learn-usb")
    assert r.status_code == 200, r.text
    body = r.json()
    assert isinstance(body, list)
    assert body[0]["pid"] == "8053"


@pytest.mark.asyncio
async def test_learn_usb_endpoint_404_missing_device(client):
    r = await client.post("/v1/devices/does-not-exist/learn-usb")
    assert r.status_code == 404
