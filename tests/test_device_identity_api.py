"""Device ``mac`` / ``chip`` fields: PATCH/GET, topology round trip, web form, identify."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from hil_controller.db.connection import get_db, init_db
from hil_controller.hosts.registry import RealHostRegistry
from hil_controller.topology.drift import topology_drift
from hil_controller.topology.export import build_export_dict
from hil_controller.topology.seeder import seed_topology

TOKEN = "test-token-for-ci"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
COOKIE = {"hil_token": TOKEN}

TOPO = """\
hosts:
  - id: rpi-a
    addr: 10.0.0.1
    transport: ssh
devices:
  # Huzzah32 on a CP2104
  - id: huzzah
    host_id: rpi-a
    kind: microcontroller
    model: Huzzah32
    serial_port: /dev/serial/by-path/platform-xhci-hcd.0-usb-0:1.3:1.0-port0
    hub_port_path: 1-1.3
  - id: c6
    host_id: rpi-a
    kind: microcontroller
    model: Feather ESP32-C6
    hub_port_path: 1-1.1.1.7
    serial_port: /dev/serial/by-path/platform-xhci-hcd.0-usb-0:1.1.1.7:1.0
    mac: 40-4C-CA-5A-75-04
    chip: ESP32-C6
"""


@pytest.fixture
async def app_topo(tmp_path: Path):
    from hil_controller.main import create_app

    topo = tmp_path / "topology.yaml"
    topo.write_text(TOPO)
    db_file = str(tmp_path / "ident.db")
    await init_db(db_file)
    await seed_topology(db_file, str(topo))
    os.environ["HIL_DB_PATH"] = db_file
    app = create_app(db_path=db_file, topology_file="")
    async with app.router.lifespan_context(app):
        app.state.topology_file = str(topo)
        app.state.host_registry = RealHostRegistry(topology_file=str(topo), db_path=db_file)
        app.state.host_registry.load()
        yield app, db_file, topo


def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", cookies=COOKIE, headers=AUTH
    )


async def _row(db_file: str, device_id: str) -> dict[str, Any]:
    async with get_db(db_file) as db:
        async with db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)) as cur:
            return dict(await cur.fetchone())


async def test_seeder_normalises_yaml_identity(app_topo):
    _, db_file, _ = app_topo
    row = await _row(db_file, "c6")
    assert (row["mac"], row["chip"]) == ("40:4c:ca:5a:75:04", "esp32c6")
    assert (await _row(db_file, "huzzah"))["mac"] is None


async def test_patch_get_save_reseed_round_trip(app_topo, tmp_path):
    app, db_file, topo = app_topo
    async with _client(app) as c:
        r = await c.patch("/v1/devices/huzzah", json={"mac": "CC-DB-A7-0C-73-A0", "chip": "ESP32"})
        assert r.status_code == 200, r.text
        assert (r.json()["mac"], r.json()["chip"]) == ("cc:db:a7:0c:73:a0", "esp32")
        got = (await c.get("/v1/devices/huzzah")).json()
        assert got["mac"] == "cc:db:a7:0c:73:a0" and got["hub_port_path"] == "1-1.3"
        assert (await c.patch("/v1/devices/huzzah", json={"mac": "5890006709"})).status_code == 422
        saved = (await c.post("/v1/topology/save")).json()
        assert saved["written"] is True
        drift = (await c.get("/v1/topology/drift")).json()
    assert drift["summary"]["reverted_on_restart"] == 0
    data = yaml.safe_load(topo.read_text())
    huzzah = next(d for d in data["devices"] if d["id"] == "huzzah")
    assert (huzzah["mac"], huzzah["chip"]) == ("cc:db:a7:0c:73:a0", "esp32")
    assert "# Huzzah32 on a CP2104" in topo.read_text()  # comments kept

    # A fresh DB seeded from the saved file carries the identity.
    fresh = str(tmp_path / "fresh.db")
    await init_db(fresh)
    await seed_topology(fresh, str(topo))
    assert (await _row(fresh, "huzzah"))["mac"] == "cc:db:a7:0c:73:a0"
    export = await build_export_dict(fresh)
    assert next(d for d in export["devices"] if d["id"] == "c6")["chip"] == "esp32c6"


async def test_reseed_keeps_a_surveyed_mac_over_a_blank_yaml(app_topo):
    app, db_file, topo = app_topo
    async with _client(app) as c:
        await c.patch("/v1/devices/huzzah", json={"mac": "cc:db:a7:0c:73:a0"})
    await seed_topology(db_file, str(topo))  # restart: YAML has no mac for huzzah
    assert (await _row(db_file, "huzzah"))["mac"] == "cc:db:a7:0c:73:a0"
    drift = await topology_drift(db_file, str(topo))
    assert drift["summary"]["reverted_on_restart"] == 0


async def test_patch_null_clears(app_topo):
    app, db_file, _ = app_topo
    async with _client(app) as c:
        r = await c.patch("/v1/devices/c6", json={"mac": None, "chip": None})
    assert r.status_code == 200 and r.json()["mac"] is None
    assert (await _row(db_file, "c6"))["chip"] is None


async def test_web_form_edits_identity(app_topo):
    app, db_file, _ = app_topo
    async with _client(app) as c:
        page = await c.get("/ui/devices/huzzah/form")
        assert page.status_code == 200 and 'name="mac"' in page.text
        form = {
            "host_id": "rpi-a", "kind": "microcontroller", "model": "Huzzah32",
            "power_control_present": "1", "mac": "CCDBA70C73A0", "chip": "esp32",
            "hub_port_path": "1-1.3",
        }
        r = await c.post("/ui/devices/huzzah", data=form, follow_redirects=False)
        assert r.status_code in (200, 303), r.text
        bad = await c.post("/ui/devices/huzzah", data={**form, "mac": "nope"})
        assert bad.status_code == 422
    row = await _row(db_file, "huzzah")
    assert (row["mac"], row["chip"]) == ("cc:db:a7:0c:73:a0", "esp32")


# --------------------------------------------------------------------------- #
# POST /v1/devices/{id}/identify with a fake host + fake esptool              #
# --------------------------------------------------------------------------- #


class FakeHost:
    """Answers the sysfs read and ``python3 -m esptool ... read_mac``."""

    def __init__(self, usb: str, esptool_out: str = "", esptool_rc: int = 0) -> None:
        self.usb = usb
        self.esptool_out = esptool_out
        self.esptool_rc = esptool_rc
        self.calls: list[list[str]] = []

    async def exec(self, argv: list[str], **_kw: Any) -> SimpleNamespace:
        self.calls.append(list(argv))
        if argv[:2] == ["bash", "-lc"] and "/sys/bus/usb/devices/" in argv[2]:
            return SimpleNamespace(stdout=self.usb, stderr="", exit_status=0)
        if argv[1:4] == ["-m", "esptool", "version"]:
            return SimpleNamespace(stdout="esptool v5.1.0", stderr="", exit_status=0)
        if "esptool" in argv:
            return SimpleNamespace(
                stdout=self.esptool_out, stderr="", exit_status=self.esptool_rc
            )
        return SimpleNamespace(stdout="", stderr="", exit_status=0)


def _registry(app, host: FakeHost, seen: list[str] | None = None) -> None:
    def _for(hid: str) -> FakeHost:
        if seen is not None:
            seen.append(hid)
        return host

    app.state.host_registry.transport_for = _for


def _esptool(host: FakeHost) -> list[list[str]]:
    """esptool sessions (not the ``esptool version`` spelling probe)."""
    return [a for a in host.calls if "esptool" in a and a[3:4] != ["version"]]


ESPTOOL_ESP32 = """Chip is ESP32-D0WD-V3 (revision v3.1)
MAC: cc:db:a7:0c:73:a0
"""


async def test_identify_uart_board_unrecorded(app_topo):
    app, db_file, _ = app_topo
    host = FakeHost("vid=10c4 pid=ea60 serial=022AF71E", ESPTOOL_ESP32)
    _registry(app, host)
    async with _client(app) as c:
        r = await c.post("/v1/devices/huzzah/identify", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["verdict"] == "unrecorded"
    assert body["observed"] == {"mac": "cc:db:a7:0c:73:a0", "chip": "esp32"}
    assert body["record_with"]["json"] == {"mac": "cc:db:a7:0c:73:a0", "chip": "esp32"}
    esptool = _esptool(host)
    assert len(esptool) == 1
    argv = esptool[0]
    assert "read_mac" in argv[-1] or "read-mac" in argv[-1]
    assert argv[argv.index("--baud") + 1] == "115200"
    assert argv[0] == "python3"  # no sudo unless asked
    assert not any(w in " ".join(argv) for w in ("write_flash", "erase", "write-flash"))
    # Nothing recorded, lease released.
    assert (await _row(db_file, "huzzah"))["mac"] is None
    async with get_db(db_file) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM device_leases WHERE released_at IS NULL"
        ) as cur:
            assert (await cur.fetchone())[0] == 0


async def test_identify_usb_jtag_board_uses_iserial_without_esptool(app_topo):
    app, _, _ = app_topo
    host = FakeHost("vid=303a pid=1001 serial=40:4C:CA:5A:75:04")
    _registry(app, host)
    async with _client(app) as c:
        r = await c.post("/v1/devices/c6/identify")
    assert r.status_code == 200, r.text
    assert r.json()["verdict"] == "match"
    assert not _esptool(host)


async def test_identify_reports_wrong_board(app_topo):
    app, _, _ = app_topo
    _registry(app, FakeHost("vid=303a pid=1001 serial=D0:CF:13:EB:37:F8"))
    async with _client(app) as c:
        r = await c.post("/v1/devices/c6/identify")
    body = r.json()
    assert body["verdict"] == "mismatch"
    assert body["detail"].startswith("wrong board at /dev/serial/by-path/")
    assert "expected 40:4c:ca:5a:75:04, saw d0:cf:13:eb:37:f8" in body["detail"]


async def test_identify_refuses_native_usb_app(app_topo):
    app, _, _ = app_topo
    host = FakeHost("vid=239a pid=8123 serial=")
    _registry(app, host)
    async with _client(app) as c:
        r = await c.post("/v1/devices/huzzah/identify")
    assert r.status_code == 422 and "1200-baud touch" in r.json()["detail"]
    assert not _esptool(host)


@pytest.mark.parametrize("usb", ["absent", "", "garbage"])
async def test_identify_refuses_unknown_usb_mode(app_topo, usb):
    """M2: nothing (readable) in sysfs is not a UART bridge: no esptool reset."""
    app, _, _ = app_topo
    host = FakeHost(usb, ESPTOOL_ESP32)
    _registry(app, host)
    async with _client(app) as c:
        r = await c.post("/v1/devices/huzzah/identify")
    assert r.status_code == 422
    assert "USB mode of huzzah is unknown" in r.json()["detail"]
    assert not _esptool(host)


async def test_identify_refuses_without_hub_port_path(app_topo):
    app, db_file, _ = app_topo
    async with get_db(db_file) as db:
        await db.execute("UPDATE devices SET hub_port_path = NULL WHERE id = 'huzzah'")
        await db.commit()
    host = FakeHost("vid=10c4 pid=ea60 serial=x", ESPTOOL_ESP32)
    _registry(app, host)
    async with _client(app) as c:
        r = await c.post("/v1/devices/huzzah/identify")
    assert r.status_code == 422 and "no usable hub_port_path" in r.json()["detail"]
    assert host.calls == []


async def test_identify_runs_on_the_hub_host_with_sudo(app_topo):
    """M3: esptool runs where the port is (hub_host_id, as firmware-bench), sudo on ask."""
    app, db_file, _ = app_topo
    async with get_db(db_file) as db:
        await db.execute(
            "INSERT OR IGNORE INTO hosts (id, role, addr, transport) "
            "VALUES ('rpi-hub', 'dut-host', '10.0.0.2', 'ssh')"
        )
        await db.execute("UPDATE devices SET hub_host_id = 'rpi-hub' WHERE id = 'huzzah'")
        await db.commit()
    host = FakeHost("vid=10c4 pid=ea60 serial=x", ESPTOOL_ESP32)
    seen: list[str] = []
    _registry(app, host, seen)
    async with _client(app) as c:
        r = await c.post("/v1/devices/huzzah/identify", json={"sudo": True})
    assert r.status_code == 200, r.text
    assert seen == ["rpi-hub"]
    argv = _esptool(host)[0]
    assert argv[0] == "sudo"


async def test_identify_rejects_the_old_baud_field(app_topo):
    app, _, _ = app_topo
    _registry(app, FakeHost("vid=10c4 pid=ea60 serial=x", ESPTOOL_ESP32))
    async with _client(app) as c:
        r = await c.post("/v1/devices/huzzah/identify", json={"baud": 921600})
    assert r.status_code == 422


async def test_identify_invalid_recorded_mac_is_422(app_topo):
    app, db_file, _ = app_topo
    async with get_db(db_file) as db:
        await db.execute("UPDATE devices SET mac = 'not-a-mac' WHERE id = 'huzzah'")
        await db.commit()
    _registry(app, FakeHost("vid=10c4 pid=ea60 serial=x", ESPTOOL_ESP32))
    async with _client(app) as c:
        r = await c.post("/v1/devices/huzzah/identify")
    assert r.status_code == 422 and "recorded mac is invalid" in r.json()["detail"]


def test_dut_host_id_matches_firmware_bench_routing():
    from hil_controller.hosts.registry import dut_host_id

    assert dut_host_id({"host_id": "a", "hub_host_id": "b"}) == "b"
    assert dut_host_id({"host_id": "a"}) == "a"
    assert dut_host_id({"host_id": "a"}, "matched") == "matched"


async def test_identify_refused_while_leased(app_topo):
    from hil_controller.queue import leases

    app, db_file, _ = app_topo
    _registry(app, FakeHost("vid=10c4 pid=ea60 serial=x", ESPTOOL_ESP32))
    await leases.acquire(db_file, kind="exclusive_device", device_id="huzzah", job_id="j1")
    async with _client(app) as c:
        r = await c.post("/v1/devices/huzzah/identify")
    assert r.status_code == 409


async def test_identify_esptool_failure_is_502(app_topo):
    app, db_file, _ = app_topo
    _registry(app, FakeHost("vid=10c4 pid=ea60 serial=x", "A fatal error occurred", 2))
    async with _client(app) as c:
        r = await c.post("/v1/devices/huzzah/identify")
    assert r.status_code == 502
    async with get_db(db_file) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM device_leases WHERE released_at IS NULL"
        ) as cur:
            assert (await cur.fetchone())[0] == 0


async def test_digits_only_mac_survives_save_and_reseed(app_topo, tmp_path):
    """YAML 1.1 (PyYAML) reads 10:06:12:18:34:56 as a base-60 int if unquoted."""
    app, db_file, topo = app_topo
    async with _client(app) as c:
        r = await c.patch("/v1/devices/huzzah", json={"mac": "10:06:12:18:34:56"})
        assert r.status_code == 200
        assert (await c.post("/v1/topology/save")).json()["written"] is True
        drift = (await c.get("/v1/topology/drift")).json()
    assert drift["summary"]["reverted_on_restart"] == 0
    data = yaml.safe_load(topo.read_text())
    huzzah = next(d for d in data["devices"] if d["id"] == "huzzah")
    assert huzzah["mac"] == "10:06:12:18:34:56"
    fresh = str(tmp_path / "fresh2.db")
    await init_db(fresh)
    await seed_topology(fresh, str(topo))
    assert (await _row(fresh, "huzzah"))["mac"] == "10:06:12:18:34:56"


async def test_unquoted_sexagesimal_mac_in_yaml_is_recovered(tmp_path):
    topo = tmp_path / "t.yaml"
    topo.write_text(
        "hosts:\n  - id: h\n    addr: 1.2.3.4\ndevices:\n"
        "  - id: d\n    host_id: h\n    mac: 10:06:12:18:34:56\n"
    )
    db = str(tmp_path / "t.db")
    await init_db(db)
    await seed_topology(db, str(topo))
    assert (await _row(db, "d"))["mac"] == "10:06:12:18:34:56"


@pytest.mark.parametrize(
    ("written", "want"),
    [
        ("10:06:12:18:34:56", "10:06:12:18:34:56"),  # YAML 1.1 base-60 int
        ("001122334455", "00:11:22:33:44:55"),  # octal int
        ("101122334455", "10:11:22:33:44:55"),  # decimal int
        ("0x1122334455", None),  # hex int: not a MAC as written, kept as text below
    ],
)
async def test_unquoted_digit_only_macs_seed_from_their_text(tmp_path, written, want):
    """L1: the seeder reads an unquoted all-digit MAC from its YAML text, so the
    base YAML 1.1 picked never turns it into a different, valid-looking MAC."""
    topo = tmp_path / "t.yaml"
    topo.write_text(
        "hosts:\n  - id: h\n    addr: 1.2.3.4\ndevices:\n"
        f"  - id: d\n    host_id: h\n    mac: {written}\n"
    )
    db = str(tmp_path / "t.db")
    await init_db(db)
    await seed_topology(db, str(topo))
    got = (await _row(db, "d"))["mac"]
    assert got == (want if want is not None else written)


def test_seed_mac_refuses_a_bare_number():
    from hil_controller.topology.seeder import _seed_mac

    assert _seed_mac({"id": "d", "mac": 1122334455}) is None
    assert _seed_mac({"id": "d", "mac": "CC-DB-A7-0C-73-A0"}) == "cc:db:a7:0c:73:a0"


async def test_identify_refuses_usb_otg_rom(app_topo):
    """A board in the USB-OTG ROM (303a:0002, an S2 in download mode) is never
    read: the ROM drops off USB when the esptool session ends (job 4d1ffabb)."""
    app, _, _ = app_topo
    host = FakeHost("vid=303a pid=0002 serial=0", ESPTOOL_ESP32)
    _registry(app, host)
    async with _client(app) as c:
        r = await c.post("/v1/devices/huzzah/identify")
    assert r.status_code == 422 and "USB-OTG ROM" in r.json()["detail"]
    assert not _esptool(host)


async def test_ws_board_id_patch_save_reseed_round_trip(app_topo, tmp_path):
    app, db_file, topo = app_topo
    async with _client(app) as c:
        r = await c.patch("/v1/devices/huzzah", json={"ws_board_id": " huzzah32 "})
        assert r.status_code == 200, r.text
        assert r.json()["ws_board_id"] == "huzzah32"
        saved = (await c.post("/v1/topology/save")).json()
        assert saved["written"] is True
        drift = (await c.get("/v1/topology/drift")).json()
    assert drift["summary"]["reverted_on_restart"] == 0
    data = yaml.safe_load(topo.read_text())
    assert next(d for d in data["devices"] if d["id"] == "huzzah")["ws_board_id"] == "huzzah32"
    fresh = str(tmp_path / "fresh-ws.db")
    await init_db(fresh)
    await seed_topology(fresh, str(topo))
    assert (await _row(fresh, "huzzah"))["ws_board_id"] == "huzzah32"
    async with _client(app) as c:
        r = await c.patch("/v1/devices/huzzah", json={"ws_board_id": None})
    assert r.json()["ws_board_id"] is None
