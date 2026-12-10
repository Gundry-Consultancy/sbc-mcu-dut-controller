"""Tests for device matching and no-match handling in the host registry."""

import pytest

from hil_controller.hosts.registry import HostRegistry, RealHostRegistry, _UnmatchedAdapter


def _registry(devices, hosts=None):
    reg = HostRegistry(topology_file="")
    reg._hosts = hosts or [{"id": "h1"}]
    reg._devices = devices
    return reg


_MCU = {
    "id": "mcu-revtft",
    "host_id": "h1",
    "kind": "microcontroller",
    "model": "Feather ESP32-S3 Reverse TFT",
    "pool": "public",
    "capabilities": ["arduino", "wippersnapper", "tft-display"],
    "status": "available",
}


def test_explicit_id_skips_pool_gate():
    reg = _registry([_MCU])
    # Job pins a pool the device is NOT in, but selects it explicitly by id.
    req = {"target": {"pool": "wippersnapper-arduino", "device": {"id": "mcu-revtft"}}}
    result = reg.find_device_for_job(req)
    assert result is not None
    _host, device = result
    assert device["id"] == "mcu-revtft"


def test_explicit_id_unavailable_no_match():
    busy = {**_MCU, "status": "busy"}
    reg = _registry([busy])
    req = {"target": {"device": {"id": "mcu-revtft"}}}
    assert reg.find_device_for_job(req) is None


def test_pool_mismatch_no_match_without_id():
    reg = _registry([_MCU])
    req = {"target": {"pool": "wippersnapper-arduino", "device": {"kind": "microcontroller"}}}
    assert reg.find_device_for_job(req) is None


def test_capability_subset_match():
    reg = _registry([_MCU])
    req = {"target": {"pool": "public", "device": {"capabilities": ["wippersnapper"]}}}
    assert reg.find_device_for_job(req) is not None


def test_capability_not_subset_no_match():
    reg = _registry([_MCU])
    req = {"target": {"pool": "public", "device": {"capabilities": ["bluetooth"]}}}
    assert reg.find_device_for_job(req) is None


@pytest.mark.asyncio
async def test_unmatched_adapter_acquire_raises():
    adapter = _UnmatchedAdapter("no device matched (pool='x')")
    with pytest.raises(RuntimeError, match="no device matched"):
        await adapter.acquire()


def test_make_adapter_routes_arduino_ws_to_exec_adapter():
    from hil_controller.adapters.arduino_ws_exec import ArduinoWsExecAdapter
    from hil_controller.hosts.local import LocalTransport

    reg = RealHostRegistry(topology_file="", db_path="db")
    # The device lives on rpi-displays (SSH) — its USB is there. "controller"
    # must still resolve to LocalTransport (the box running hil-controller),
    # NOT an SSH transport to the device's host.
    reg._hosts = [{"id": "rpi-displays", "addr": "192.168.1.234", "ssh_user": "pi"}]
    device = {
        "id": "mcu-revtft",
        "host_id": "rpi-displays",
        "hub_port_path": "1-1.1.1.4",
    }
    request = {
        "payload": {"kind": "git-source", "source": {"repo": "r", "ref": "m", "setup": []}},
        "params": {"exec": {"build_host": "controller", "flash_mode": "usbip", "pio_env": "e"}},
    }
    adapter = reg.make_adapter(reg._hosts[0], device, request, "job-1")
    assert isinstance(adapter, ArduinoWsExecAdapter)
    # controller == local; usbip server (dut-host) is rpi-displays
    assert isinstance(adapter.controller_transport, LocalTransport)
    assert adapter.server_addr == "192.168.1.234"


def test_make_adapter_routes_plain_git_source_to_git_deploy():
    from hil_controller.adapters.git_deploy import GitDeployAdapter

    reg = RealHostRegistry(topology_file="", db_path="db")
    reg._hosts = [{"id": "rpi", "addr": "10.0.0.5", "ssh_user": "pi"}]
    device = {"id": "sbc-1", "host_id": "rpi"}
    request = {
        "payload": {"kind": "git-source", "source": {"repo": "r", "ref": "m"}},
        "params": {},
    }
    adapter = reg.make_adapter(reg._hosts[0], device, request, "job-2")
    assert isinstance(adapter, GitDeployAdapter)


@pytest.mark.asyncio
async def test_get_adapter_overlays_db_hardware_fields_onto_topology_device(tmp_path):
    """get_adapter must overlay the DB's authoritative hardware-addressing fields
    (serial_port / hub / solenoid / build_target) onto the matched topology
    device — the topology file is only a seed. Regression: the CI HIL job flashed
    to an empty ``--port ''`` because the matched topology entry lacked the
    serial_port that lived only in the DB."""
    from hil_controller.adapters.firmware_bench import FirmwareBenchAdapter
    from hil_controller.db.connection import get_db, init_db, insert_job

    db_file = str(tmp_path / "reg.db")
    await init_db(db_file)
    async with get_db(db_file) as db:
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, status, serial_port, "
            "hub_host_id, hub_port_path, solenoid_channel, build_target) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "mcu-x",
                "rpi-displays",
                "microcontroller",
                "available",
                "/dev/serial/by-path/the-port",
                "rpi-displays",
                "1-1.2",
                4,
                "qtpy_esp32s3_n4r2",
            ),
        )
        await db.commit()
        await insert_job(
            db,
            job_id="j-enrich",
            request_json={
                "script": "firmware-bench",
                "target": {"device": {"id": "mcu-x"}, "pool": "public"},
                "params": {"firmware": {"path": "/tmp/fw.bin"}, "stages": [{"type": "flash"}]},
                "payload": {},
            },
            secrets_profile="bench-protomq",
            exclusive_host=False,
        )

    reg = RealHostRegistry(topology_file="", db_path=db_file)
    reg._hosts = [{"id": "rpi-displays", "addr": "192.168.1.234", "ssh_user": "pi"}]
    # Topology device deliberately LACKS the hardware fields (mirrors production).
    reg._devices = [
        {
            "id": "mcu-x",
            "host_id": "rpi-displays",
            "status": "available",
            "pool": "public",
            "kind": "microcontroller",
            "capabilities": [],
        }
    ]

    adapter = await reg.get_adapter("j-enrich")
    assert isinstance(adapter, FirmwareBenchAdapter)
    assert adapter.device["serial_port"] == "/dev/serial/by-path/the-port"
    assert adapter.device["hub_port_path"] == "1-1.2"
    assert adapter.device["solenoid_channel"] == 4
    assert adapter.device["build_target"] == "qtpy_esp32s3_n4r2"


@pytest.mark.asyncio
async def test_get_adapter_rejects_job_when_device_db_unavailable(tmp_path):
    """A device the DB has flagged unavailable (e.g. a wedged host pending
    reboot) must NOT get a real adapter — the job is rejected with the reason,
    so new jobs are gated off a wedged host."""
    from hil_controller.db.connection import get_db, init_db, insert_job
    from hil_controller.hosts.registry import _UnmatchedAdapter

    db_file = str(tmp_path / "reg2.db")
    await init_db(db_file)
    async with get_db(db_file) as db:
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, status, unavailable_kind, unavailable_reason) "
            "VALUES ('mcu-x','rpi-displays','microcontroller','unavailable','temporary',"
            "'host USB stack wedged — rpi-displays reboot required')"
        )
        await db.commit()
        await insert_job(
            db,
            job_id="j-gated",
            request_json={
                "script": "firmware-bench",
                "target": {"device": {"id": "mcu-x"}, "pool": "public"},
                "params": {"firmware": {"path": "/tmp/fw.bin"}},
                "payload": {},
            },
            secrets_profile="bench-protomq",
            exclusive_host=False,
        )

    reg = RealHostRegistry(topology_file="", db_path=db_file)
    reg._hosts = [{"id": "rpi-displays", "addr": "192.168.1.234", "ssh_user": "pi"}]
    reg._devices = [
        {
            "id": "mcu-x",
            "host_id": "rpi-displays",
            "status": "available",
            "pool": "public",
            "kind": "microcontroller",
            "capabilities": [],
        }
    ]

    adapter = await reg.get_adapter("j-gated")
    assert isinstance(adapter, _UnmatchedAdapter)
    with pytest.raises(RuntimeError, match="wedged"):
        await adapter.acquire()


@pytest.mark.asyncio
async def test_get_adapter_rejects_legacy_maintenance_status(tmp_path):
    """A UI-set non-available status (legacy 'maintenance') also gates jobs off."""
    from hil_controller.db.connection import get_db, init_db, insert_job
    from hil_controller.hosts.registry import _UnmatchedAdapter

    db_file = str(tmp_path / "reg3.db")
    await init_db(db_file)
    async with get_db(db_file) as db:
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, status) "
            "VALUES ('mcu-m','h','microcontroller','maintenance')"
        )
        await db.commit()
        await insert_job(
            db,
            job_id="j-maint",
            request_json={"script": "firmware-bench", "target": {"device": {"id": "mcu-m"}}},
            secrets_profile="bench-protomq",
            exclusive_host=False,
        )
    reg = RealHostRegistry(topology_file="", db_path=db_file)
    reg._hosts = [{"id": "h", "addr": "10.0.0.1"}]
    reg._devices = [{"id": "mcu-m", "host_id": "h", "pool": "public", "kind": "microcontroller"}]
    adapter = await reg.get_adapter("j-maint")
    assert isinstance(adapter, _UnmatchedAdapter)
    assert "maintenance" in adapter.reason


@pytest.mark.asyncio
async def test_every_device_column_reaches_the_job_device(tmp_path):
    """Every ``devices`` column (bar the availability bookkeeping) reaches the job's
    device dict. Regression for the 2026-12-09 matrix (infra 3): get_adapter's
    hand-kept SELECT dropped ``mac`` / ``chip``, so jobs ran ``verify_identity:
    auto`` as off. A column added later fails this test until it reaches jobs
    too (or is listed in DEVICE_ROW_NOT_FOR_JOBS on purpose)."""
    from hil_controller.db.connection import get_db, init_db, insert_job
    from hil_controller.hosts.registry import DEVICE_ROW_NOT_FOR_JOBS

    db_file = str(tmp_path / "cols.db")
    await init_db(db_file)
    json_values = {
        "capabilities_json": '["cap-sentinel"]',
        "usb_json": '{"vid": "1a86", "pid": "55d4"}',
        "power_hub_json": '{"url": "http://192.0.2.1", "port": 2}',
    }
    async with get_db(db_file) as db:
        async with db.execute("PRAGMA table_info(devices)") as cur:
            cols = [(r["name"], (r["type"] or "").upper()) for r in await cur.fetchall()]
        values: dict[str, object] = {}
        for i, (name, ctype) in enumerate(cols):
            if name in json_values:
                values[name] = json_values[name]
            elif "INT" in ctype:
                values[name] = 100 + i
            elif "REAL" in ctype:
                values[name] = 0.5 + i
            else:
                values[name] = f"sentinel-{name}"
        values.update(id="mcu-all", host_id="h", status="available")
        await db.execute(
            f"INSERT INTO devices ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
            tuple(values.values()),
        )
        await db.commit()
        await insert_job(
            db,
            job_id="j-cols",
            request_json={"script": "firmware-bench", "target": {"device": {"id": "mcu-all"}}},
            secrets_profile="bench-protomq",
            exclusive_host=False,
        )
    reg = RealHostRegistry(topology_file="", db_path=db_file)
    reg._hosts = [{"id": "h", "addr": "10.0.0.1"}]
    # The topology entry carries only what matching needs (as in production).
    reg._devices = [{"id": "mcu-all", "host_id": "h", "pool": "public", "kind": "k"}]
    seen: dict[str, object] = {}

    def capture(host, device, request, job_id):  # noqa: ANN001
        seen.update(device)
        return object()

    reg.make_adapter = capture  # type: ignore[method-assign]
    await reg.get_adapter("j-cols")
    assert seen, "get_adapter did not reach make_adapter"
    missing = sorted(
        name for name, _t in cols
        if name not in DEVICE_ROW_NOT_FOR_JOBS and seen.get(name) != values[name]
    )
    assert missing == []
    for name in DEVICE_ROW_NOT_FOR_JOBS:
        assert name not in seen
    # Decoded JSON columns under their topology keys.
    assert seen["usb"] == {"vid": "1a86", "pid": "55d4"}
    assert seen["capabilities"] == ["cap-sentinel"]
    # The new identity columns specifically (#52 / #54).
    assert seen["mac"] == "sentinel-mac" and seen["chip"] == "sentinel-chip"
    assert seen["ws_board_id"] == "sentinel-ws_board_id"


@pytest.mark.asyncio
async def test_db_null_identity_clears_a_stale_topology_value(tmp_path):
    """PATCH {"mac": null} must stop a stale topology MAC from enforcing."""
    from hil_controller.db.connection import get_db, init_db, insert_job

    db_file = str(tmp_path / "null.db")
    await init_db(db_file)
    async with get_db(db_file) as db:
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, status, serial_port) "
            "VALUES ('m','h','k','available','/dev/ttyACM0')"
        )
        await db.commit()
        await insert_job(
            db,
            job_id="j-null",
            request_json={"script": "firmware-bench", "target": {"device": {"id": "m"}}},
            secrets_profile="bench-protomq",
            exclusive_host=False,
        )
    reg = RealHostRegistry(topology_file="", db_path=db_file)
    reg._hosts = [{"id": "h", "addr": "10.0.0.1"}]
    reg._devices = [{
        "id": "m", "host_id": "h", "pool": "public", "kind": "k",
        "mac": "aa:bb:cc:dd:ee:ff", "chip": "esp32", "ws_board_id": "old",
        "serial_port": "/dev/topology-port", "flasher": "esptool",
    }]
    seen: dict[str, object] = {}
    reg.make_adapter = lambda h, d, r, j: seen.update(d) or object()  # type: ignore[method-assign]
    await reg.get_adapter("j-null")
    assert seen["mac"] is None and seen["chip"] is None and seen["ws_board_id"] is None
    # Other NULL columns still fall back to the topology value.
    assert seen["flasher"] == "esptool"
    assert seen["serial_port"] == "/dev/ttyACM0"
