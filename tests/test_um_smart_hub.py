"""power_control: um-hub (Unexpected Maker Smart USB Hub) against a fake hub.

Covers the client (switch + read-back, errors, the controller-port guard and
the endpoint allow-list), every power path (job stages, job on-demand power,
the reconciler's presence-first probe, manual API/MCP/web), the cascade
power-up hook, and the topology/API round-trips.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from hil_controller import host_recovery
from hil_controller.adapters import um_smart_hub as umh
from hil_controller.adapters.um_smart_hub import (
    UmHubError,
    UmHubForbiddenPortError,
    UmHubPortPower,
    UmSmartHubClient,
    normalize_power_hub,
    um_hub_power_up,
    um_hub_status,
    validate_device_power,
)
from hil_controller.db.connection import get_db, init_db
from hil_controller.topology.drift import topology_drift
from hil_controller.topology.export import build_export_dict
from hil_controller.topology.seeder import seed_topology
from tests.fake_um_hub import BASE_URL, FakeUmHub

NODE = "/dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.1.4:1.0"
TOKEN = "test-token-for-ci"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _device(n: int = 3, **kw: Any) -> dict[str, Any]:
    return {
        "id": "mcu-c5",
        "host_id": "rpi-hil003",
        "kind": "microcontroller",
        "model": "esp32-c5",
        "serial_port": NODE,
        "hub_port_path": f"1-1.1.1.{n + 1}",
        "power_control": "um-hub",
        "power_hub": {"url": BASE_URL, "port": n},
        **kw,
    }


@pytest.fixture
def no_sleep(monkeypatch):
    async def _instant(_s: float) -> None:
        return None

    import hil_controller.adapters.bench_stages as bs
    import hil_controller.adapters.firmware_bench as fb
    import hil_controller.device_power as dp

    for mod in (umh, host_recovery, bs, fb, dp):
        monkeypatch.setattr(mod.asyncio, "sleep", _instant)


@pytest.fixture
def hub(monkeypatch) -> FakeUmHub:
    fake = FakeUmHub()
    fake.install(monkeypatch)
    return fake


class _R:
    def __init__(self, status: int = 0, out: str = "") -> None:
        self.exit_status = status
        self.stdout = out
        self.stderr = ""


class LinkedHost:
    """SSH host whose by-path node exists iff the hub port feeding it is on."""

    def __init__(self, hub: FakeUmHub, n: int = 3, *, dead_board: bool = False) -> None:
        self.hub, self.n, self.dead = hub, n, dead_board
        self.calls: list[str] = []

    async def exec(self, argv: list[str], **_kw: Any) -> _R:
        self.calls.append(" ".join(argv))
        if argv[:2] == ["test", "-e"]:
            return _R(0 if self.hub.enabled[self.n] and not self.dead else 1)
        return _R(0, "")


# --------------------------------------------------------------------------- #
# validation: the controller port is unreachable                              #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("port", [0, -1, 7, "x", None])
def test_bad_ports_are_rejected(port):
    with pytest.raises(ValueError):
        normalize_power_hub({"url": BASE_URL, "port": port})


def test_port_zero_names_the_controller():
    with pytest.raises(UmHubForbiddenPortError, match="ESP32-S3 controller"):
        normalize_power_hub({"url": BASE_URL, "port": 0})


@pytest.mark.parametrize("path", ["1-1.1.1.1", "1-1.1.1.8", "1-1.1.1.9", "1-1.1.1.10"])
def test_hub_port_path_must_match_and_never_be_the_controller(path):
    with pytest.raises(UmHubForbiddenPortError):
        normalize_power_hub({"url": BASE_URL, "port": 1}, hub_port_path=path)


def test_protected_usb_paths_are_refused():
    with pytest.raises(UmHubForbiddenPortError, match="protected"):
        normalize_power_hub(
            {"url": BASE_URL, "port": 1},
            hub_port_path="1-1.1.1.2",
            protected_paths=["1-1.1.1.2"],
        )


def test_normalize_and_cross_field_rules():
    assert normalize_power_hub({"host": "192.168.1.108", "port": "4"},
                               hub_port_path="1-1.1.1.5") == {"url": BASE_URL, "port": 4}
    assert validate_device_power(None, None) is None
    with pytest.raises(ValueError, match="needs power_hub"):
        validate_device_power("um-hub", None)
    with pytest.raises(ValueError, match="only used with"):
        validate_device_power("bridge-port", {"url": BASE_URL, "port": 1})
    with pytest.raises(ValueError, match="unknown key"):
        normalize_power_hub({"url": BASE_URL, "port": 1, "power_mode": "boot"})


async def test_client_refuses_port_zero_without_any_request(hub):
    client = UmSmartHubClient(BASE_URL)
    for n in (0, 7):
        with pytest.raises(UmHubForbiddenPortError):
            await client.set_port(n, False)
        with pytest.raises(UmHubForbiddenPortError):
            await client.port(n)
    assert hub.calls == []


async def test_client_allow_list_blocks_every_other_endpoint(hub):
    client = UmSmartHubClient(BASE_URL)
    for method, path in [("POST", "/api/hub/ports"), ("POST", "/api/hub/usbs3"),
                         ("POST", "/api/usbs3"), ("POST", "/api/hub/reboot"),
                         ("POST", "/api/settings"), ("POST", "/api/schedules"),
                         ("GET", "/api/settings/schema"), ("DELETE", "/api/port")]:
        with pytest.raises(UmHubForbiddenPortError):
            await client._request(method, path)
    assert hub.calls == []


# --------------------------------------------------------------------------- #
# switching with read-back; failures claim no state change                    #
# --------------------------------------------------------------------------- #


async def test_on_off_with_readback_and_audit(hub):
    records: list[dict] = []

    async def audit(rec):
        records.append(rec)

    power = UmHubPortPower(UmSmartHubClient(BASE_URL), 3, device_id="d", source="t",
                           audit=audit)
    after = await power.off()
    assert after["enabled"] is False and hub.enabled[3] is False
    assert await power.is_on() is False
    after = await power.on()
    assert after["enabled"] is True and after["volts"] > 4
    assert hub.posts() == [("/api/port", {"n": "3", "on": "0"}),
                           ("/api/port", {"n": "3", "on": "1"})]
    assert [(r["requested"], r["ok"], r["before"]["enabled"], r["after"]["enabled"])
            for r in records] == [("off", True, True, False), ("on", True, False, True)]
    assert all(r["usb_port"] == 4 and r["url"] == BASE_URL for r in records)
    assert hub.forbidden_calls() == []


async def test_ignored_switch_is_an_error_not_a_state_change(hub):
    """The firmware answers 200 and does nothing for a switch it ignores."""
    hub.stuck.add(2)
    records: list[dict] = []

    async def audit(rec):
        records.append(rec)

    power = UmHubPortPower(UmSmartHubClient(BASE_URL), 2, audit=audit)
    with pytest.raises(UmHubError, match="did not apply"):
        await power.off()
    assert hub.enabled[2] is True
    assert records[-1]["ok"] is False and "did not apply" in records[-1]["error"]


@pytest.mark.parametrize("mode", ["http500", "timeout"])
async def test_errors_and_timeouts_are_recorded_and_change_nothing(hub, mode):
    if mode == "http500":
        hub.fail_status = 500
    else:
        hub.timeout = True
    records: list[dict] = []

    async def audit(rec):
        records.append(rec)

    power = UmHubPortPower(UmSmartHubClient(BASE_URL), 1, audit=audit)
    with pytest.raises(UmHubError):
        await power.off()
    assert hub.enabled[1] is True
    assert records and records[-1]["ok"] is False and records[-1]["error"]
    assert records[-1]["after"] is None
    assert await power.is_on() is None  # unknown, never guessed


async def test_power_cycle_detects_gone_and_back(hub, no_sleep):
    host = LinkedHost(hub, 3)

    async def present():
        return (await host.exec(["test", "-e", NODE])).exit_status == 0

    power = UmHubPortPower(UmSmartHubClient(BASE_URL), 3)
    assert await power.power_cycle(off_s=0.1, settle_s=0, present=present) is True
    assert [q["on"] for _p, q in hub.posts()] == ["0", "1"]
    assert hub.enabled[3] is True


async def test_status_reads_power_mode_and_never_writes(hub):
    status = await um_hub_status(BASE_URL, devices=[{"device_id": "mcu-c5", "port": 3}])
    assert status["ok"] and status["hub"]["fw"] == "2.3.0"
    assert status["hub"]["s3_usb_connected"] is True
    assert [p["power_mode"] for p in status["ports"]] == ["boot"] * 6
    assert status["ports"][2]["device_id"] == "mcu-c5" and status["ports"][2]["usb_port"] == 4
    assert hub.posts() == []


# --------------------------------------------------------------------------- #
# cascade power-up hook                                                       #
# --------------------------------------------------------------------------- #


async def test_power_up_only_turns_on_ports_that_read_off(hub, no_sleep):
    hub.enabled.update({1: False, 4: False})
    ports = [{"url": BASE_URL, "port": n, "device_id": f"d{n}"} for n in (1, 2, 3, 4, 5, 6)]
    result = await um_hub_power_up(ports, passes=2)
    assert [r["switched"] for r in result] == [[f"{BASE_URL}#1", f"{BASE_URL}#4"], []]
    assert hub.posts() == [("/api/port", {"n": "1", "on": "1"}),
                           ("/api/port", {"n": "4", "on": "1"})]
    assert all(hub.enabled.values())
    assert hub.forbidden_calls() == []


async def test_power_up_never_switches_an_unreadable_hub(hub, no_sleep):
    hub.fail_status = 503
    result = await um_hub_power_up([{"url": BASE_URL, "port": 1}], passes=2)
    assert hub.posts() == []
    assert all(r["errors"] for r in result)


async def test_power_up_retries_a_failed_port_next_pass(hub, no_sleep):
    hub.enabled[5] = False
    hub.stuck.add(5)
    first = await um_hub_power_up([{"url": BASE_URL, "port": 5}], passes=1)
    assert first[0]["errors"]
    hub.stuck.clear()
    second = await um_hub_power_up([{"url": BASE_URL, "port": 5}], passes=1)
    assert second[0]["switched"] == [f"{BASE_URL}#5"]


# --------------------------------------------------------------------------- #
# reconciler presence-first probe                                             #
# --------------------------------------------------------------------------- #


def _registry(ssh: Any):
    return lambda host_id: {"rpi-hil003": ssh}[host_id]


async def test_present_device_is_never_switched(hub, no_sleep):
    ssh = LinkedHost(hub, 3)
    present, reason = await host_recovery.probe_device_presence(_device(), _registry(ssh))
    assert (present, reason) == (True, host_recovery.PRESENT_BEFORE_POWER)
    assert hub.calls == []  # not even a read


async def test_absent_with_port_off_is_powered_then_restored_off(hub, no_sleep):
    hub.enabled[3] = False
    ssh = LinkedHost(hub, 3)
    present, reason = await host_recovery.probe_device_presence(_device(), _registry(ssh))
    assert present is True and reason is None
    assert [q["on"] for _p, q in hub.posts()] == ["1", "0"]
    assert hub.enabled[3] is False  # the observed state


async def test_absent_with_port_on_is_left_on(hub, no_sleep):
    ssh = LinkedHost(hub, 3, dead_board=True)
    present, reason = await host_recovery.probe_device_presence(_device(), _registry(ssh))
    assert present is False and "power left on" in reason and "occupied" in reason
    assert hub.posts() == [] and hub.enabled[3] is True


async def test_absent_off_dead_board_restored_off(hub, no_sleep):
    hub.enabled[3] = False
    ssh = LinkedHost(hub, 3, dead_board=True)
    present, reason = await host_recovery.probe_device_presence(_device(), _registry(ssh))
    assert present is False and "after powering" in reason
    assert [q["on"] for _p, q in hub.posts()] == ["1", "0"] and hub.enabled[3] is False


@pytest.mark.parametrize("case", ["unreadable", "fault", "empty", "passive"])
async def test_probe_switches_nothing_when_it_should_not(hub, no_sleep, case):
    hub.enabled[3] = False
    ssh = LinkedHost(hub, 3)
    active = True
    if case == "unreadable":
        hub.fail_status = 500
    elif case == "fault":
        hub.fault[3] = True
    elif case == "empty":
        hub.occupied[3] = False
    else:
        active = False
    present, reason = await host_recovery.probe_device_presence(
        _device(), _registry(ssh), active_power=active
    )
    assert present is False
    assert "not switched" in reason or "passive" in reason
    assert hub.posts() == []


async def test_bad_config_never_reaches_the_hub(hub, no_sleep):
    ssh = LinkedHost(hub, 0)
    dev = _device(hub_port_path="1-1.1.1.1", power_hub={"url": BASE_URL, "port": 0})
    present, reason = await host_recovery.probe_device_presence(dev, _registry(ssh))
    assert present is False and "invalid" in reason
    assert hub.calls == []


# --------------------------------------------------------------------------- #
# job stages + on-demand job power                                            #
# --------------------------------------------------------------------------- #


async def test_power_cycle_stage_uses_the_hub_port(hub, no_sleep):
    from hil_controller.adapters.bench_stages import BenchContext, _stage_power_cycle

    ssh = LinkedHost(hub, 3)
    lines: list[str] = []
    ctx = BenchContext(dut_transport=ssh, hub_transport=ssh, flash_serial_port=NODE,
                       log_serial_port=NODE, device=_device(), emit=lines.append)
    await _stage_power_cycle({"type": "power_cycle"}, ctx)
    assert [q for _p, q in hub.posts()] == [{"n": "3", "on": "0"}, {"n": "3", "on": "1"}]
    assert hub.enabled[3] is True
    assert any("um-hub" in ln and "power off" in ln for ln in lines)


async def test_power_cycle_stage_hub_error_is_an_infra_stage_error(hub, no_sleep):
    from hil_controller.adapters.bench_stages import BenchContext, StageError, _stage_power_cycle

    hub.fail_status = 500
    ssh = LinkedHost(hub, 3)
    ctx = BenchContext(dut_transport=ssh, hub_transport=ssh, flash_serial_port=NODE,
                       device=_device())
    with pytest.raises(StageError, match="infra error"):
        await _stage_power_cycle({"type": "power_cycle"}, ctx)
    assert hub.enabled[3] is True


async def test_stage_refuses_the_controller_port(hub, no_sleep):
    from hil_controller.adapters.bench_stages import BenchContext, StageError, _stage_power_cycle

    ssh = LinkedHost(hub, 3)
    dev = _device(hub_port_path="1-1.1.1.1", power_hub={"url": BASE_URL, "port": 0})
    ctx = BenchContext(dut_transport=ssh, hub_transport=ssh, flash_serial_port=NODE, device=dev)
    with pytest.raises(StageError, match="controller"):
        await _stage_power_cycle({"type": "power_cycle"}, ctx)
    assert hub.calls == []


async def test_recovery_power_cycles_through_the_hub(hub, no_sleep):
    from hil_controller.adapters.bench_stages import BenchContext, _hub_power_cycle, _port_power

    ssh = LinkedHost(hub, 3)
    ctx = BenchContext(dut_transport=ssh, hub_transport=ssh, flash_serial_port=NODE,
                       device=_device())
    port = _port_power(ctx)
    assert isinstance(port, UmHubPortPower)
    await _hub_power_cycle(ctx, port, off_s=0.1, settle_s=0)
    assert [q["on"] for _p, q in hub.posts()] == ["0", "1"]


def _adapter(device: dict[str, Any], ssh: Any):
    from hil_controller.adapters.firmware_bench import FirmwareBenchAdapter

    return FirmwareBenchAdapter(controller_transport=ssh, dut_transport=ssh, hub_transport=ssh,
                                job_id="j1", device=device, params={})


async def test_job_leaves_a_port_found_on_as_found(hub, no_sleep):
    ssh = LinkedHost(hub, 3)
    a = _adapter(_device(), ssh)
    await a._power_on_dut()
    await a._power_off_dut()
    assert hub.posts() == [] and hub.enabled[3] is True


async def test_job_restores_a_port_found_off(hub, no_sleep):
    hub.enabled[3] = False
    ssh = LinkedHost(hub, 3)
    a = _adapter(_device(), ssh)
    await a._power_on_dut()
    assert hub.enabled[3] is True
    await a._power_off_dut()
    assert [q["on"] for _p, q in hub.posts()] == ["1", "0"] and hub.enabled[3] is False


async def test_job_with_unreadable_hub_switches_nothing(hub, no_sleep):
    hub.fail_status = 500
    a = _adapter(_device(), LinkedHost(hub, 3))
    await a._power_on_dut()
    await a._power_off_dut()
    assert hub.posts() == []


# --------------------------------------------------------------------------- #
# topology seed / export / drift / save                                       #
# --------------------------------------------------------------------------- #

TOPO = f"""\
hosts:
  - id: rpi-hil003
    addr: 192.168.1.180
    power_up:
      mode: cascade
      after_channels:
      - {{type: um-hub, url: {BASE_URL}, usb_path: "1-1.1.1"}}
devices:
  - id: mcu-c5
    host_id: rpi-hil003
    kind: microcontroller
    hub_port_path: 1-1.1.1.4
    power_control: um-hub
    power_hub: {{url: {BASE_URL}, port: 3}}
  - id: mcu-bad
    host_id: rpi-hil003
    kind: microcontroller
    hub_port_path: 1-1.1.1.1
    power_control: um-hub
    power_hub: {{url: {BASE_URL}, port: 0}}
"""


async def _seed(tmp_path: Path, text: str = TOPO) -> tuple[str, Path]:
    topo = tmp_path / "topology.yaml"
    topo.write_text(text)
    db = str(tmp_path / "t.db")
    await init_db(db)
    await seed_topology(db, str(topo))
    return db, topo


async def test_seed_export_drift_round_trip(tmp_path):
    db, topo = await _seed(tmp_path)
    async with get_db(db) as conn:
        rows = {r["id"]: dict(r) for r in await (
            await conn.execute("SELECT id, power_hub_json FROM devices")).fetchall()}
    assert json.loads(rows["mcu-c5"]["power_hub_json"]) == {"url": BASE_URL, "port": 3}
    assert rows["mcu-bad"]["power_hub_json"] is None  # the controller port is never seeded
    export = {d["id"]: d for d in (await build_export_dict(db))["devices"]}
    assert export["mcu-c5"]["power_hub"] == {"url": BASE_URL, "port": 3}
    assert "power_hub" not in export["mcu-bad"]
    drift = await topology_drift(db, str(topo))
    assert [i for i in drift["items"] if i["id"] == "mcu-c5"] == []


async def test_save_writes_power_hub_and_reseeds_exactly(tmp_path):
    from hil_controller.topology.save import save_topology

    db, topo = await _seed(tmp_path, TOPO.split("  - id: mcu-bad", maxsplit=1)[0])
    async with get_db(db) as conn:
        await conn.execute(
            "UPDATE devices SET power_hub_json=?, hub_port_path='1-1.1.1.6' WHERE id='mcu-c5'",
            (json.dumps({"url": BASE_URL, "port": 5}),),
        )
        await conn.commit()
    result = await save_topology(db, str(topo))
    assert result["written"] is True
    assert "port: 5" in topo.read_text()
    fresh = str(tmp_path / "fresh.db")
    await init_db(fresh)
    await seed_topology(fresh, str(topo))
    assert [i for i in (await topology_drift(fresh, str(topo)))["items"]
            if i["id"] == "mcu-c5"] == []


# --------------------------------------------------------------------------- #
# HTTP API: PATCH/GET round-trip, manual power, host status, web form, MCP    #
# --------------------------------------------------------------------------- #


@pytest.fixture
async def api(tmp_path, monkeypatch):
    from hil_controller.hosts.registry import RealHostRegistry
    from hil_controller.main import create_app

    db, topo = await _seed(tmp_path, TOPO.split("  - id: mcu-bad", maxsplit=1)[0] + """\
  - id: mcu-plain
    host_id: rpi-hil003
    kind: microcontroller
    hub_port_path: 1-1.1.1.2
""")
    os.environ["HIL_DB_PATH"] = db
    app = create_app(db_path=db, topology_file="")
    async with app.router.lifespan_context(app):
        app.state.host_registry = RealHostRegistry(topology_file=str(topo), db_path=db)
        app.state.host_registry.load()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                               headers=AUTH, cookies={"hil_token": TOKEN}) as c:
            yield c, db


async def test_patch_get_round_trip_power_hub_and_usb(api):
    c, _db = api
    r = await c.patch("/v1/devices/mcu-plain", json={
        "power_control": "um-hub", "power_hub": {"url": "192.168.1.108", "port": 1},
        "usb": {"vid": "303A", "pid": "1001"}, "usb_serial": "D0:CF:13:EB:37:F8",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["power_control"] == "um-hub"
    assert body["power_hub"] == {"url": BASE_URL, "port": 1}
    assert body["usb"] == {"vid": "303a", "pid": "1001"}
    assert body["usb_serial"] == "D0:CF:13:EB:37:F8" and body["hub_port_path"] == "1-1.1.1.2"
    assert (await c.get("/v1/devices/mcu-plain")).json()["power_hub"] == body["power_hub"]
    # leaving um-hub drops the hub config
    r = await c.patch("/v1/devices/mcu-plain", json={"power_control": None})
    assert r.json()["power_hub"] is None and r.json()["power_control"] is None
    r = await c.patch("/v1/devices/mcu-plain", json={"usb": None})
    assert r.json()["usb"] is None


@pytest.mark.parametrize("patch", [
    {"power_control": "um-hub", "power_hub": {"url": BASE_URL, "port": 0}},
    {"power_control": "um-hub", "power_hub": {"url": BASE_URL, "port": 4}},  # path is .2
    {"power_control": "um-hub"},  # no hub
    {"hub_port_path": "1-1.1.1.1"},  # moves mcu-c5 onto the controller port
    {"power_hub": {"url": BASE_URL, "port": 1}},  # on mcu-c5: path .4 mismatches
    {"usb": {"vid": "zz", "pid": "1"}},
])
async def test_patch_rejects_unsafe_or_inconsistent_power(api, patch):
    c, _db = api
    target = "mcu-c5" if set(patch) <= {"hub_port_path", "power_hub"} else "mcu-plain"
    r = await c.patch(f"/v1/devices/{target}", json=patch)
    assert r.status_code == 422, r.text


async def test_manual_power_api_reads_back_and_audits(api, hub, no_sleep):
    c, db = api
    r = await c.get("/v1/devices/mcu-c5/power")
    assert r.status_code == 200
    state = r.json()
    assert state["kind"] == "um-hub" and state["powered"] is True
    assert state["port"]["power_mode"] == "boot" and state["hub"]["fw"] == "2.3.0"
    r = await c.post("/v1/devices/mcu-c5/power", json={"action": "off"})
    assert r.status_code == 200 and r.json()["state"]["powered"] is False
    r = await c.post("/v1/devices/mcu-c5/power", json={"action": "cycle", "off_s": 0})
    assert r.status_code == 200 and hub.enabled[3] is True
    assert [q["on"] for _p, q in hub.posts()] == ["0", "0", "1"]
    hub.fail_status = 500
    r = await c.post("/v1/devices/mcu-c5/power", json={"action": "on"})
    assert r.status_code == 502
    async with get_db(db) as conn:
        events = [(r["event"], json.loads(r["detail_json"]).get("ok")) for r in await (
            await conn.execute("SELECT event, detail_json FROM audit_log "
                               "WHERE event LIKE 'power.%' ORDER BY id")).fetchall()]
    assert events.count(("power.um_hub.switch", True)) == 3
    assert ("power.um_hub.switch", False) in events and ("power.manual", False) in events
    assert hub.forbidden_calls() == []


async def test_manual_power_refuses_a_job_held_device_and_unpowered_ones(api, hub):
    c, db = api
    async with get_db(db) as conn:
        await conn.execute(
            "INSERT INTO jobs (id, state, assigned_device, created_at, request_json) "
            "VALUES ('job-1', 'running', 'mcu-c5', '2026-12-09', '{}')"
        )
        await conn.commit()
    r = await c.post("/v1/devices/mcu-c5/power", json={"action": "off"})
    assert r.status_code == 409 and "job-1" in r.text
    assert hub.posts() == []
    assert (await c.post("/v1/devices/mcu-plain/power", json={"action": "on"})).status_code == 409
    assert (await c.post("/v1/devices/mcu-c5/power", json={"action": "bulk"})).status_code == 422


async def test_host_power_hubs_status(api, hub):
    c, _db = api
    r = await c.get("/v1/hosts/rpi-hil003/power-hubs")
    assert r.status_code == 200
    (status,) = r.json()["hubs"]
    assert status["ok"] and status["ports"][2]["device_id"] == "mcu-c5"
    assert {p["power_mode"] for p in status["ports"]} == {"boot"}
    assert hub.posts() == []
    assert (await c.get("/v1/hosts/nope/power-hubs")).status_code == 404


async def test_web_ui_power_button_and_form(api, hub, no_sleep):
    c, db = api
    r = await c.post("/ui/devices/mcu-c5/power/off")
    assert r.status_code == 200 and "Read back: off" in r.text
    assert hub.enabled[3] is False
    form = {"id": "mcu-plain", "host_id": "rpi-hil003", "kind": "microcontroller",
            "hub_port_path": "1-1.1.1.2", "power_control": "um-hub",
            "power_control_present": "1", "power_hub_url": "192.168.1.108",
            "power_hub_port": "1", "status": "available"}
    r = await c.post("/ui/devices/mcu-plain", data=form)
    assert r.status_code in (200, 303)
    async with get_db(db) as conn:
        row = await (await conn.execute(
            "SELECT power_control, power_hub_json FROM devices WHERE id='mcu-plain'")).fetchone()
    assert row["power_control"] == "um-hub"
    assert json.loads(row["power_hub_json"]) == {"url": BASE_URL, "port": 1}
    r = await c.post("/ui/devices/mcu-plain", data={**form, "power_hub_port": "0"})
    assert "ESP32-S3 controller" in r.text
    async with get_db(db) as conn:
        row = await (await conn.execute(
            "SELECT power_hub_json FROM devices WHERE id='mcu-plain'")).fetchone()
    assert json.loads(row["power_hub_json"])["port"] == 1  # unchanged


async def test_mcp_power_tools_proxy_the_api():
    from mcp.shared.memory import create_connected_server_and_client_session

    from hil_controller.mcp_server import ControllerClient, create_server

    seen: list[httpx.Request] = []

    def backend(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    server = create_server(ControllerClient("http://bench", "tok",
                                            transport=httpx.MockTransport(backend)))
    async with create_connected_server_and_client_session(server) as session:
        names = {t.name: t for t in (await session.list_tools()).tools}
        assert names["device_power_status"].annotations.readOnlyHint
        assert names["device_power"].annotations.destructiveHint
        assert names["host_power_hubs"].annotations.readOnlyHint
        await session.call_tool("device_power", {"device_id": "mcu-c5", "action": "cycle"})
        await session.call_tool("device_power_status", {"device_id": "mcu-c5"})
        bad = await session.call_tool("device_power", {"device_id": "mcu-c5", "action": "bulk"})
        assert bad.isError
    assert [(r.method, r.url.path) for r in seen] == [
        ("POST", "/v1/devices/mcu-c5/power"), ("GET", "/v1/devices/mcu-c5/power")]
    assert json.loads(seen[0].content) == {"action": "cycle", "off_s": 2.0, "force": False}



async def test_cascade_step_for_host_uses_the_db_ports(tmp_path, hub, no_sleep):
    db, _topo = await _seed(tmp_path)
    hub.enabled.update({3: False, 1: False})  # port 1 has no device record
    result = await umh.um_hub_cascade_step(db, "rpi-hil003")
    assert [r["switched"] for r in result] == [[f"{BASE_URL}#3"], []]
    assert hub.enabled[1] is False  # only device ports are touched
    async with get_db(db) as conn:
        row = await (await conn.execute(
            "SELECT subject, detail_json FROM audit_log WHERE event='power.um_hub.switch'"
        )).fetchone()
    assert row["subject"] == "power-up:rpi-hil003"
    assert json.loads(row["detail_json"])["requested"] == "on"
    assert await umh.um_hub_cascade_step(db, "no-such-host") == []


# --------------------------------------------------------------------------- #
# reply lost after the hub applied the switch                                 #
# --------------------------------------------------------------------------- #


async def test_lost_reply_records_the_real_state(hub):
    hub.timeout_after_apply = True
    records: list[dict] = []

    async def audit(rec):
        records.append(rec)

    power = UmHubPortPower(UmSmartHubClient(BASE_URL), 2, audit=audit)
    with pytest.raises(UmHubError):
        await power.off()
    assert hub.enabled[2] is False  # the hub did apply it
    assert records[-1]["ok"] is False and records[-1]["after"]["enabled"] is False


async def test_failed_cycle_never_leaves_the_dut_dark(hub, no_sleep):
    hub.timeout_after_apply = True
    power = UmHubPortPower(UmSmartHubClient(BASE_URL), 2)
    with pytest.raises(UmHubError):
        await power.power_cycle(off_s=0, settle_s=0)
    assert hub.enabled[2] is True
    assert [q["on"] for _p, q in hub.posts()] == ["0", "1"]


async def test_failed_stage_cycle_restores_power(hub, no_sleep):
    from hil_controller.adapters.bench_stages import BenchContext, StageError, _stage_power_cycle

    hub.timeout_after_apply = True
    ssh = LinkedHost(hub, 3)
    ctx = BenchContext(dut_transport=ssh, hub_transport=ssh, flash_serial_port=NODE,
                       device=_device())
    with pytest.raises(StageError):
        await _stage_power_cycle({"type": "power_cycle"}, ctx)
    assert hub.enabled[3] is True


async def test_failed_manual_cycle_restores_power(api, hub, no_sleep):
    c, _db = api
    hub.timeout_after_apply = True
    r = await c.post("/v1/devices/mcu-c5/power", json={"action": "cycle", "off_s": 0})
    assert r.status_code == 502
    assert hub.enabled[3] is True


async def test_web_ui_refuses_a_job_held_device(api, hub):
    c, db = api
    async with get_db(db) as conn:
        await conn.execute(
            "INSERT INTO jobs (id, state, assigned_device, created_at, request_json) "
            "VALUES ('job-2', 'flashing', 'mcu-c5', '2026-12-09', '{}')"
        )
        await conn.commit()
    r = await c.post("/ui/devices/mcu-c5/power/off")
    assert "job-2" in r.text and hub.posts() == []


async def test_reseed_keeps_a_patched_hub_that_fits_the_live_path(tmp_path):
    """PATCH moved the DUT (path + port) without a topology save: a restart must
    not pair the old YAML port with the new live path (that would seed NULL)."""
    db, topo = await _seed(tmp_path, TOPO.split("  - id: mcu-bad", maxsplit=1)[0])
    async with get_db(db) as conn:
        await conn.execute(
            "UPDATE devices SET power_hub_json=?, hub_port_path='1-1.1.1.6' WHERE id='mcu-c5'",
            (json.dumps({"url": BASE_URL, "port": 5}),),
        )
        await conn.commit()
    await seed_topology(db, str(topo))
    async with get_db(db) as conn:
        row = await (await conn.execute(
            "SELECT power_hub_json FROM devices WHERE id='mcu-c5'")).fetchone()
    assert json.loads(row["power_hub_json"]) == {"url": BASE_URL, "port": 5}


async def test_live_topology_maker_hub_ports(tmp_path):
    """run/topology.yaml: the six Smart USB Hub DUTs map API port n -> 1-1.1.1.<n+1>
    and nothing points at the hub's controller (1-1.1.1.1)."""
    repo = Path(__file__).resolve().parents[1]
    db = str(tmp_path / "live.db")
    await init_db(db)
    await seed_topology(db, str(repo / "run" / "topology.yaml"))
    async with get_db(db) as conn:
        rows = [dict(r) for r in await (await conn.execute(
            "SELECT id, hub_port_path, power_hub_json FROM devices "
            "WHERE power_control='um-hub'")).fetchall()]
        ctrl = await (await conn.execute(
            "SELECT id FROM devices WHERE hub_port_path='1-1.1.1.1'")).fetchall()
    assert len(rows) == 6 and not ctrl
    for r in rows:
        hub = json.loads(r["power_hub_json"])
        assert r["hub_port_path"] == f"1-1.1.1.{hub['port'] + 1}"
    assert sorted(json.loads(r["power_hub_json"])["port"] for r in rows) == [1, 2, 3, 4, 5, 6]


async def test_job_teardown_turns_back_on_a_port_found_on(hub, no_sleep):
    """A mid-job cycle whose ON genuinely failed leaves the port off: teardown
    restores the ON the job found, so an always-on DUT is not left dark."""
    from hil_controller.adapters.bench_stages import BenchContext, StageError, _stage_power_cycle

    ssh = LinkedHost(hub, 3)
    a = _adapter(_device(), ssh)
    await a._power_on_dut()  # found on, left on
    real_switch = hub._switch

    def _on_fails(n: int, on: bool) -> None:
        if not on:
            real_switch(n, on)  # OFF applies; ON is ignored (hub refuses it)

    hub._switch = _on_fails  # type: ignore[method-assign]
    ctx = BenchContext(dut_transport=ssh, hub_transport=ssh, flash_serial_port=NODE,
                       device=_device())
    with pytest.raises(StageError):
        await _stage_power_cycle({"type": "power_cycle"}, ctx)
    assert hub.enabled[3] is False
    hub._switch = real_switch  # type: ignore[method-assign]
    await a._power_off_dut()
    assert hub.enabled[3] is True


# --------------------------------------------------------------------------- #
# review fixes (2026-12-09)                                                   #
# --------------------------------------------------------------------------- #

HUB_PATHS = {BASE_URL: "1-1.1.1"}


class _RecordingSsh:
    """A host transport that records every command (nothing may run)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def exec(self, argv: list[str], **_kw: Any) -> _R:
        self.calls.append(" ".join(argv))
        return _R(0, "")


# H1: manual solenoid power goes through the host-aware factory -------------- #
async def test_manual_power_never_switches_a_hub_feed_channel(api, monkeypatch):
    """rpi-hil003 ch0 feeds the Maker hub. A device row that still holds
    solenoid_channel 0 (runtime-preserved from before #48) must not be
    switchable through POST /v1/devices/{id}/power (or the MCP tool, which
    calls it): that would cut the hub and every DUT behind it."""
    c, db = api
    async with get_db(db) as conn:
        await conn.execute("UPDATE hosts SET hub_feed_channels_json='[0]' WHERE id='rpi-hil003'")
        await conn.execute("UPDATE devices SET solenoid_channel=0 WHERE id='mcu-plain'")
        await conn.commit()
    ssh = _RecordingSsh()
    app = c._transport.app  # type: ignore[attr-defined]
    monkeypatch.setattr(app.state.host_registry, "transport_for", lambda _h: ssh)
    for action in ("off", "cycle", "on"):
        r = await c.post("/v1/devices/mcu-plain/power", json={"action": action})
        assert r.status_code == 409, r.text
        assert "feeds a whole hub" in r.text
    assert ssh.calls == []


async def test_resolved_solenoid_adapter_carries_the_hub_feeds(tmp_path):
    from hil_controller.adapters.solenoid_hub import HubFeedChannelError
    from hil_controller.device_power import NoPowerControlError, resolve_device_power

    db, _topo = await _seed(tmp_path, TOPO.split("  - id: mcu-bad", maxsplit=1)[0])
    async with get_db(db) as conn:
        await conn.execute("UPDATE hosts SET hub_feed_channels_json='[0]' WHERE id='rpi-hil003'")
        await conn.commit()
    ssh = _RecordingSsh()

    class _Reg:
        def transport_for(self, _host: str) -> _RecordingSsh:
            return ssh

    dev = {"id": "mcu-x", "host_id": "rpi-hil003", "solenoid_channel": 2}
    power = await resolve_device_power(dev, _Reg(), db_path=db)
    assert power.kind == "solenoid" and power.impl.hub_feed_channels == frozenset({0})
    with pytest.raises(HubFeedChannelError):  # the adapter guard is live as a backstop
        await power.impl.port_off(0)
    with pytest.raises(NoPowerControlError, match="feeds a whole hub"):
        await resolve_device_power({**dev, "solenoid_channel": 0}, _Reg(), db_path=db)
    with pytest.raises(NoPowerControlError, match="hub-feed guard"):
        await resolve_device_power(dev, _Reg(), db_path="")  # no DB: no guard, so refused
    assert ssh.calls == []


# H2: the cascade step is registered and its errors fail the power-up -------- #
class _TreeHost:
    def __init__(self, tree: set[str]) -> None:
        self.tree = tree
        self.calls: list[str] = []

    async def exec(self, argv: list[str], **_kw: Any) -> _R:
        self.calls.append(" ".join(argv))
        if argv[:2] == ["ls", "-1"]:
            return _R(0, "\n".join(sorted(self.tree)))
        if argv[:2] == ["test", "-e"]:
            name = argv[2].rsplit("/", 1)[-1]
            return _R(0 if name in self.tree else 1)
        return _R(0, "")


UM_STEP = {"type": "um-hub", "url": BASE_URL, "usb_path": "1-1.1.1"}


async def test_app_startup_registers_the_um_hub_power_up_step(api):
    assert host_recovery.POWER_UP_HOOKS.get(umh.POWER_UP_STEP) is not None


async def test_power_up_runs_the_um_hub_step_each_pass(tmp_path, hub, no_sleep, monkeypatch):
    db, _topo = await _seed(tmp_path)
    monkeypatch.setitem(
        host_recovery.POWER_UP_HOOKS, umh.POWER_UP_STEP, umh.make_um_hub_power_up_hook(db)
    )
    hub.enabled.update({3: False, 1: False})  # mcu-c5 is port 3; port 1 has no device
    host = _TreeHost({"usb1", "1-1", "1-1.1", "1-1.1.1"})
    result = await host_recovery.power_up_host(
        host,
        channel_nodes=[(4, "/dev/a4")],
        power_up={"mode": "cascade", "after_channels": [UM_STEP],
                  "expect_hubs": ["1-1.1.1"]},
        host_id="rpi-hil003",
    )
    assert result.ok, result.describe()
    assert [(h["type"], h["pass"], h["status"]) for h in result.hooks] == [
        ("um-hub", 1, "ok"), ("um-hub", 2, "ok")]
    assert hub.enabled[3] is True and hub.enabled[1] is False
    assert [q for _p, q in hub.posts()] == [{"n": "3", "on": "1"}]  # ON once, only port 3
    assert hub.forbidden_calls() == []


@pytest.mark.parametrize("fault", ["http", "no-main-5v"])
async def test_um_hub_step_error_fails_the_power_up(tmp_path, hub, no_sleep, monkeypatch, fault):
    db, _topo = await _seed(tmp_path)
    monkeypatch.setitem(
        host_recovery.POWER_UP_HOOKS, umh.POWER_UP_STEP, umh.make_um_hub_power_up_hook(db)
    )
    hub.enabled[3] = False
    if fault == "http":
        hub.fail_status = 500  # hub unreachable / erroring on every pass
    else:
        hub.main5v = False  # the port switches on, but nothing powers it
    host = _TreeHost({"usb1", "1-1", "1-1.1", "1-1.1.1"})
    result = await host_recovery.power_up_host(
        host,
        channel_nodes=[(4, "/dev/a4")],
        power_up={"mode": "cascade", "after_channels": [UM_STEP], "max_passes": 3},
        host_id="rpi-hil003",
    )
    assert not result.ok
    assert result.failed_hooks and result.failed_hooks[0].startswith("um-hub (failed: ")
    assert "after_channels step(s) FAILED: um-hub" in result.describe()
    assert result.passes == 3
    assert all(h["status"].startswith("failed: ") for h in result.hooks)


async def test_um_hub_step_needs_a_declared_hub(tmp_path, hub, no_sleep):
    db, _topo = await _seed(tmp_path)
    hook = umh.make_um_hub_power_up_hook(db)
    with pytest.raises(ValueError, match="url and usb_path"):
        await hook(None, {"type": "um-hub", "url": BASE_URL}, host_id="rpi-hil003", pass_no=1)
    # a step for another hub switches nothing on this one
    hub.enabled[3] = False
    await hook(None, {"type": "um-hub", "url": "http://10.0.0.9", "usb_path": "1-1.2"},
               host_id="rpi-hil003", pass_no=1)
    assert hub.posts() == []


async def test_live_topology_declares_the_maker_hub_step():
    import yaml

    repo = Path(__file__).resolve().parents[1]
    topo = yaml.safe_load((repo / "run" / "topology.yaml").read_text(encoding="utf-8"))
    host = next(h for h in topo["hosts"] if h["id"] == "rpi-hil003")
    assert umh.hub_usb_paths(host["power_up"]) == {"http://192.168.1.108": "1-1.1.1"}


# M3: the full path must be the declared hub's port; one device per port ----- #
@pytest.mark.parametrize("path, match", [
    ("1-1.4", "not USB port 4 of the Smart USB Hub at 1-1.1.1"),  # another hub's .4
    ("1-1.1.2.4", "not USB port 4"),
    (None, "needs hub_port_path"),
])
def test_full_hub_port_path_is_checked(path, match):
    with pytest.raises(ValueError, match=match):
        validate_device_power("um-hub", {"url": BASE_URL, "port": 3},
                              hub_port_path=path, hub_paths=HUB_PATHS)
    assert validate_device_power("um-hub", {"url": BASE_URL, "port": 3},
                                 hub_port_path="1-1.1.1.4", hub_paths=HUB_PATHS) == {
        "url": BASE_URL, "port": 3}


def test_hub_must_be_declared_on_the_host():
    with pytest.raises(ValueError, match="not declared"):
        validate_device_power("um-hub", {"url": BASE_URL, "port": 3},
                              hub_port_path="1-1.1.1.4", hub_paths={})


def test_protected_path_matches_by_port_chain():
    with pytest.raises(UmHubForbiddenPortError, match="protected"):
        umh.check_protected_paths("1-1.1.1.4", ["2-1.1.1.4"])  # same chain, other bus


async def test_patch_rejects_a_port_another_device_holds(api):
    c, db = api
    async with get_db(db) as conn:
        await conn.execute(
            "INSERT INTO devices (id, host_id, kind, status, power_control, power_hub_json) "
            "VALUES ('mcu-other', 'rpi-hil003', 'microcontroller', 'available', 'um-hub', ?)",
            (json.dumps({"url": BASE_URL, "port": 1}),),
        )
        await conn.commit()
    r = await c.patch("/v1/devices/mcu-plain", json={
        "power_control": "um-hub", "power_hub": {"url": BASE_URL, "port": 1}})
    assert r.status_code == 422 and "already the power of device mcu-other" in r.text
    # A device on another hub's port .4 can't claim this hub's port 3.
    r = await c.patch("/v1/devices/mcu-plain", json={
        "hub_port_path": "1-1.4", "power_control": "um-hub",
        "power_hub": {"url": BASE_URL, "port": 3}})
    assert r.status_code == 422 and "not USB port 4" in r.text
    # Re-saving mcu-c5's own port is not a clash with itself.
    r = await c.patch("/v1/devices/mcu-c5", json={"power_hub": {"url": BASE_URL, "port": 3}})
    assert r.status_code == 200, r.text


async def test_seed_refuses_a_second_claim_and_a_foreign_path(tmp_path):
    db, topo = await _seed(tmp_path, TOPO.split("  - id: mcu-bad", maxsplit=1)[0] + f"""\
  - id: mcu-dupe
    host_id: rpi-hil003
    kind: microcontroller
    hub_port_path: 1-1.1.1.4
    power_control: um-hub
    power_hub: {{url: {BASE_URL}, port: 3}}
  - id: mcu-genesys
    host_id: rpi-hil003
    kind: microcontroller
    hub_port_path: 1-1.2
    power_control: um-hub
    power_hub: {{url: {BASE_URL}, port: 1}}
""")
    async with get_db(db) as conn:
        rows = {r["id"]: r["power_hub_json"] for r in await (
            await conn.execute("SELECT id, power_hub_json FROM devices")).fetchall()}
    assert json.loads(rows["mcu-c5"]) == {"url": BASE_URL, "port": 3}
    assert rows["mcu-dupe"] is None and rows["mcu-genesys"] is None  # seeded, unpowered
    drift = await topology_drift(db, str(topo))
    assert [i for i in drift["items"] if i["id"].startswith("mcu-")] == []


# M4: switching is authorised like job submission ---------------------------- #
async def test_manual_power_needs_pool_capability_and_admin_for_force(api, hub, no_sleep):
    from tests.test_auth_policy import _mint_token

    c, db = api

    async def _post(token: str, body: dict[str, Any]) -> Any:
        return await c.post("/v1/devices/mcu-c5/power", json=body,
                            headers={"Authorization": f"Bearer {token}"})

    other_pool = await _mint_token(db, pool="ci-only", capabilities=["trusted-firmware"])
    r = await _post(other_pool, {"action": "off"})
    assert r.status_code == 403 and "Pool 'public'" in r.text
    no_cap = await _mint_token(db, pool="public")
    r = await _post(no_cap, {"action": "off"})
    assert r.status_code == 403 and "trusted-firmware" in r.text
    ci = await _mint_token(db, pool="public", capabilities=["trusted-firmware"])
    r = await _post(ci, {"action": "off", "force": True})
    assert r.status_code == 403 and "admin" in r.text
    assert hub.posts() == []
    r = await _post(ci, {"action": "off"})
    assert r.status_code == 200 and hub.enabled[3] is False
    admin = await _mint_token(db, pool="public", capabilities=["trusted-firmware", "admin"])
    r = await _post(admin, {"action": "on", "force": True})
    assert r.status_code == 200 and hub.enabled[3] is True


# M5: enabled is not powered without the hub's rails ------------------------- #
@pytest.mark.parametrize("rail", ["main5v", "upstream5v"])
async def test_on_without_hub_rails_is_an_infra_error(hub, rail):
    hub.enabled[3] = False
    setattr(hub, rail, False)
    with pytest.raises(UmHubError, match="enabled but not powered"):
        await UmSmartHubClient(BASE_URL).set_port(3, True)
    assert hub.enabled[3] is True  # switched, but not claimed as powered
    # OFF needs no rails.
    await UmSmartHubClient(BASE_URL).set_port(3, False)


async def test_power_state_needs_the_rails(api, hub):
    c, _db = api
    hub.main5v = False
    state = (await c.get("/v1/devices/mcu-c5/power")).json()
    assert state["port"]["enabled"] is True and state["powered"] is False
    assert "main 5V absent" in state["note"]
    r = await c.post("/v1/devices/mcu-c5/power", json={"action": "on"})
    assert r.status_code == 502 and "not powered" in r.text


class _BackPoweredHost(LinkedHost):
    """The board stays enumerated whatever the hub port does (powered from elsewhere)."""

    async def exec(self, argv: list[str], **_kw: Any) -> _R:
        self.calls.append(" ".join(argv))
        return _R(0, "")


async def test_power_cycle_stage_fails_when_dut_survives_the_off(hub, no_sleep):
    """VBUS read back off, yet the DUT never leaves the bus: the OFF had no
    effect on the DUT. Fail as power_control_ineffective, port back on."""
    from hil_controller.adapters.bench_stages import (
        BenchContext,
        HostUsbWedgedError,
        PowerControlIneffectiveError,
        _stage_power_cycle,
    )

    ssh = _BackPoweredHost(hub, 3)
    ctx = BenchContext(dut_transport=ssh, hub_transport=ssh, flash_serial_port=NODE,
                       log_serial_port=NODE, device=_device())
    with pytest.raises(
        PowerControlIneffectiveError,
        match="um-hub port reported off but mcu-c5 still enumerated.*back-powered or "
        "wrong port mapping",
    ) as info:
        # short window (sleep is stubbed here)
        await _stage_power_cycle({"type": "power_cycle", "disappear_timeout_s": 0.2}, ctx)
    assert not isinstance(info.value, HostUsbWedgedError)
    # the read-back proved VBUS off: its own code, still infra
    assert info.value.code == "power_backfeed_suspected"
    assert "power_backfeed_suspected: infra error, not a test verdict" in str(info.value)
    assert [q["on"] for _p, q in hub.posts()] == ["0", "1"]
    assert hub.enabled[3] is True


async def test_power_cycle_stage_back_powered_tolerated_when_not_required(hub, no_sleep):
    from hil_controller.adapters.bench_stages import BenchContext, _stage_power_cycle

    ssh = _BackPoweredHost(hub, 3)
    lines: list[str] = []
    ctx = BenchContext(dut_transport=ssh, hub_transport=ssh, flash_serial_port=NODE,
                       log_serial_port=NODE, device=_device(), emit=lines.append)
    await _stage_power_cycle(
        {"type": "power_cycle", "require_power_drop": False, "disappear_timeout_s": 0.2,
         "reappear_timeout_s": 0.2},
        ctx,
    )
    assert hub.enabled[3] is True
    assert any("still present" in ln for ln in lines)


async def test_recovery_cycle_through_hub_fails_when_dut_survives_the_off(hub, no_sleep):
    from hil_controller.adapters.bench_stages import (
        BenchContext,
        PowerControlIneffectiveError,
        _hub_power_cycle,
        _port_power,
    )

    ssh = _BackPoweredHost(hub, 3)
    ctx = BenchContext(dut_transport=ssh, hub_transport=ssh, flash_serial_port=NODE,
                       log_serial_port=NODE, device=_device())
    with pytest.raises(PowerControlIneffectiveError):
        await _hub_power_cycle(ctx, _port_power(ctx), off_s=0.1, settle_s=0, stage={})
    assert hub.enabled[3] is True
