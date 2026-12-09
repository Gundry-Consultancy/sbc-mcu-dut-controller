"""Hub-feed guard in the solenoid adapter, host protected_usb_paths, and the
host power-up routine (usable outside the auto-reboot path).

Follow-ups to the #45 review (2026-12-09):
- a hub-feed channel (rpi-hil003 ch0) is refused by ``SolenoidHubAdapter``
  itself, so every route (web all-off, per-channel, per-device, BOOTSEL,
  stages) inherits the guard;
- ``protected_usb_paths`` (rpi-hil003 ``1-1.1.1.1``, the Maker hub's own
  controller) is never reset, flashed, opened or power-switched;
- ``power_up_host`` verifies the hub-feed hub enumerated, runs per-host
  ``after_channels`` hooks, and a host that came back with a hub dark is not
  rebooted again in a loop.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
import yaml
from httpx import ASGITransport, AsyncClient

from hil_controller import host_recovery as hr
from hil_controller.adapters.bench_stages import BenchContext, StageError, run_stages
from hil_controller.adapters.flashers.base import Artifact
from hil_controller.adapters.solenoid_hub import (
    HubFeedChannelError,
    SolenoidHubAdapter,
)
from hil_controller.db.connection import get_db, init_db
from hil_controller.hosts.base import ExecResult
from hil_controller.topology.drift import topology_drift
from hil_controller.topology.export import build_export_dict
from hil_controller.topology.seeder import seed_topology
from hil_controller.usb_protection import (
    device_protected_hit,
    port_chain,
    protected_hit,
)

TOKEN = "test-token-for-ci"
COOKIE = {"hil_token": TOKEN}
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
SRC = Path(__file__).resolve().parents[1] / "src" / "hil_controller"


def _result(exit_status: int = 0, stdout: str = "", stderr: str = "") -> MagicMock:
    r = MagicMock(spec=ExecResult)
    r.exit_status = exit_status
    r.stdout = stdout
    r.stderr = stderr
    return r


def _transport() -> AsyncMock:
    t = AsyncMock()
    t.exec = AsyncMock(return_value=_result(0))
    return t


def _cli_calls(t: AsyncMock) -> list[list[str]]:
    return [c.args[0][2:] for c in t.exec.call_args_list if "solenoid_hub_cli" in " ".join(
        c.args[0])]


async def _instant(_s: float) -> None:
    return None


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(hr.asyncio, "sleep", _instant)


# --------------------------------------------------------------------------- #
# SolenoidHubAdapter: hub feeds are refused by the adapter itself
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "call",
    [
        lambda hub: hub.port_off(0),
        lambda hub: hub.power_cycle(0),
        lambda hub: hub.samd51_uf2(0),
        lambda hub: hub.bootsel_entry(power_channel=0, bootsel_channel=8),
    ],
    ids=["port_off", "power_cycle", "samd51_uf2", "bootsel_entry"],
)
async def test_adapter_refuses_to_cut_a_hub_feed(call) -> None:
    t = _transport()
    hub = SolenoidHubAdapter(transport=t, hub_feed_channels=[0])
    with pytest.raises(HubFeedChannelError, match="feeds a whole hub"):
        await call(hub)
    assert _cli_calls(t) == []


async def test_adapter_all_off_skips_hub_feeds() -> None:
    t = _transport()
    hub = SolenoidHubAdapter(transport=t, hub_feed_channels=[0])
    results = await hub.all_off()
    assert [r.channel for r in results if r.status != "skipped"] == [1, 2, 3, 4, 5, 6, 7]
    assert [(r.channel, r.status) for r in results if r.status == "skipped"] == [(0, "skipped")]
    calls = _cli_calls(t)
    assert ["all_off"] not in calls
    assert {c[1] for c in calls} == {"1", "2", "3", "4", "5", "6", "7"}
    # bulk OFF = one long press per channel (CLI port_on pulse), no normalising ON
    assert all(c[0] == "port_on" and "--on-duration" in c for c in calls)
    assert [c[1] for c in calls] == ["1", "2", "3", "4", "5", "6", "7"]


async def test_adapter_without_feeds_presses_every_channel() -> None:
    """No more CLI blanket all_off: it sends short-then-long on each channel."""
    t = _transport()
    results = await SolenoidHubAdapter(transport=t).all_off()
    assert [r.channel for r in results] == list(range(8))
    calls = _cli_calls(t)
    assert ["all_off"] not in calls
    assert [c[1] for c in calls if "--on-duration" in c] == [str(c) for c in range(8)]


async def test_adapter_allows_on_pulse_on_a_feed() -> None:
    t = _transport()
    await SolenoidHubAdapter(transport=t, hub_feed_channels=[0]).port_on(0)
    assert _cli_calls(t) == [["port_on", "0"]]


def test_every_adapter_construction_in_src_passes_hub_feeds() -> None:
    """A new route that builds the adapter without the host's feeds would bypass
    the guard: every construction must pass hub_feed_channels (or go through
    solenoid_hub_for_host / bench_stages._solenoid)."""
    offenders = []
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"SolenoidHubAdapter\(", text):
            if text[m.start() - 6 : m.start()] == "class ":
                continue
            depth, i = 1, m.end()
            while depth and i < len(text):
                depth += {"(": 1, ")": -1}.get(text[i], 0)
                i += 1
            if "hub_feed_channels" not in text[m.end() : i]:
                offenders.append(f"{path.name}:{text.count(chr(10), 0, m.start()) + 1}")
    assert offenders == []


# --------------------------------------------------------------------------- #
# Web routes: every power button inherits the adapter guard
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def feed_app(tmp_path: Path):
    db_file = str(tmp_path / "bench.db")
    os.environ["HIL_DB_PATH"] = db_file
    from hil_controller.main import create_app

    app = create_app(db_path=db_file)
    async with app.router.lifespan_context(app):
        async with get_db(db_file) as db:
            await db.execute(
                "INSERT INTO hosts (id, role, addr, transport, capabilities_json, status, "
                "hub_feed_channels_json, protected_usb_paths_json) VALUES "
                "('rpi-hil003','microcontroller-fleet','10.0.0.3','ssh','[]','available',"
                "'[0]','[\"1-1.1.1.1\"]')"
            )
            await db.execute(
                "INSERT INTO devices (id, host_id, hub_host_id, hub_port_path, solenoid_channel, "
                "kind, model, capabilities_json, status, pool) VALUES "
                "('revtft','rpi-hil003','rpi-hil003','1-1.1.1.2',0,'microcontroller','x','[]',"
                "'available','public'),"
                "('metro','rpi-hil003','rpi-hil003','1-1.1.3',2,'microcontroller','x','[]',"
                "'available','public')"
            )
            await db.commit()
        registry = MagicMock()
        transport = _transport()
        registry.transport_for = MagicMock(return_value=transport)
        app.state.host_registry = registry
        app.state.stub_transport = transport
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c, app


async def test_web_all_off_never_cuts_the_feed(feed_app) -> None:
    client, app = feed_app
    r = await client.post("/ui/hosts/rpi-hil003/solenoid/all-off", cookies=COOKIE)
    assert r.status_code == 200 and "left as found" in r.text
    calls = _cli_calls(app.state.stub_transport)
    assert ["all_off"] not in calls
    assert not any(c[1:2] == ["0"] for c in calls)


@pytest.mark.parametrize("action", ["off", "cycle"])
async def test_web_host_channel_off_and_cycle_refuse_the_feed(feed_app, action) -> None:
    client, app = feed_app
    r = await client.post(f"/ui/hosts/rpi-hil003/solenoid/ch/0/{action}", cookies=COOKIE)
    assert "feeds a whole hub" in r.text and "alert-error" in r.text
    assert _cli_calls(app.state.stub_transport) == []


async def test_web_host_channel_off_still_works_on_device_channel(feed_app) -> None:
    client, app = feed_app
    r = await client.post("/ui/hosts/rpi-hil003/solenoid/ch/2/off", cookies=COOKIE)
    assert "alert-success" in r.text
    # the long (OFF) press on ch 2
    assert any(
        c[:2] == ["port_on", "2"] and "--on-duration" in c
        for c in _cli_calls(app.state.stub_transport)
    )


@pytest.mark.parametrize("route", ["power/off", "reset"])
async def test_web_device_off_and_reset_refuse_a_feed_device(feed_app, route) -> None:
    client, app = feed_app
    r = await client.post(f"/ui/devices/revtft/{route}", cookies=COOKIE)
    assert "feeds a whole hub" in r.text and "alert-error" in r.text
    assert _cli_calls(app.state.stub_transport) == []


async def test_web_bootsel_refuses_the_feed(feed_app) -> None:
    client, app = feed_app
    r = await client.post("/ui/hosts/rpi-hil003/solenoid/bootsel/0", cookies=COOKIE)
    assert "feeds a whole hub" in r.text and "alert-error" in r.text
    assert _cli_calls(app.state.stub_transport) == []


async def test_stage_power_cycle_cannot_cut_feed_even_if_called_directly() -> None:
    """Belt and braces: a stage-built adapter carries ctx.hub_feed_channels."""
    from hil_controller.adapters.bench_stages import _solenoid

    t = _transport()
    ctx = BenchContext(
        dut_transport=t, hub_transport=t, flash_serial_port="/dev/x",
        hub_feed_channels=frozenset({0}),
    )
    with pytest.raises(HubFeedChannelError):
        await _solenoid(ctx).power_cycle(0)


# --------------------------------------------------------------------------- #
# protected_usb_paths
# --------------------------------------------------------------------------- #


def test_protected_matching_is_exact() -> None:
    prot = ["1-1.1.1.1"]
    assert protected_hit("1-1.1.1.1", prot) == "1-1.1.1.1"
    assert protected_hit("1-1.1.1.10", prot) is None  # the hub's CH347
    assert protected_hit("1-1.1.1", prot) is None
    by_path = "/dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.1.1:1.0"
    assert protected_hit(by_path, prot) == "1-1.1.1.1"
    assert protected_hit(by_path.replace("1.1.1.1:", "1.1.1.10:"), prot) is None
    assert protected_hit("/dev/ttyACM0", prot) is None
    assert port_chain("/dev/serial/by-path/platform-x.usb-usb-0:1.3:1.0-port0") == "1.3"
    assert device_protected_hit({"hub_port_path": "1-1.1.1.2"}, prot) is None
    assert "hub_port_path" in (device_protected_hit({"hub_port_path": "1-1.1.1.1"}, prot) or "")


TOPO = """\
hosts:
  - id: rpi-hil003
    addr: 10.0.0.3
    hub_feed_channels: [0]
    protected_usb_paths: ["1-1.1.1.1"]
    power_up: {mode: cascade, order: [4, 1], expect_hubs: ["1-1.1.1"]}
  - id: rpi-plain
    addr: 10.0.0.4
devices:
  - id: hubctl
    host_id: rpi-hil003
    kind: microcontroller
    hub_port_path: 1-1.1.1.1
  - id: revtft
    host_id: rpi-hil003
    kind: microcontroller
    hub_port_path: 1-1.1.1.2
    serial_port: /dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.1.2:1.0
"""


async def _seeded(tmp_path: Path) -> tuple[str, Path]:
    topo = tmp_path / "topology.yaml"
    topo.write_text(TOPO)
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    await seed_topology(db_path, str(topo))
    return db_path, topo


async def test_protected_paths_seed_export_no_drift_and_refuse_device(tmp_path) -> None:
    from hil_controller.usb_protection import host_protected_usb_paths

    db_path, topo = await _seeded(tmp_path)
    assert await host_protected_usb_paths(db_path, "rpi-hil003") == ["1-1.1.1.1"]
    assert await host_protected_usb_paths(db_path, "rpi-plain") == []
    async with get_db(db_path) as db:
        ids = [r["id"] for r in await (await db.execute("SELECT id FROM devices")).fetchall()]
    assert ids == ["revtft"]  # the hub controller record was refused, not seeded
    hosts = {h["id"]: h for h in (await build_export_dict(db_path))["hosts"]}
    assert hosts["rpi-hil003"]["protected_usb_paths"] == ["1-1.1.1.1"]
    assert "protected_usb_paths" not in hosts["rpi-plain"]
    drift = await topology_drift(db_path, str(topo))
    assert not [i for i in drift["items"] if i.get("section") == "hosts"], drift["items"]


async def test_protected_paths_round_trip_through_topology_save(tmp_path) -> None:
    from hil_controller.main import create_app

    db_path, topo = await _seeded(tmp_path)
    os.environ["HIL_DB_PATH"] = db_path
    app = create_app(db_path=db_path, topology_file="")
    async with app.router.lifespan_context(app):
        app.state.topology_file = str(topo)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=HEADERS
        ) as c:
            host = (await c.get("/v1/hosts/rpi-hil003")).json()
            assert host["protected_usb_paths"] == ["1-1.1.1.1"]
            assert (await c.post("/v1/topology/save")).json()["written"] is True
    saved = {h["id"]: h for h in yaml.safe_load(topo.read_text())["hosts"]}
    assert saved["rpi-hil003"]["protected_usb_paths"] == ["1-1.1.1.1"]


async def test_patch_device_onto_protected_path_is_refused(tmp_path) -> None:
    from hil_controller.main import create_app

    db_path, _topo = await _seeded(tmp_path)
    os.environ["HIL_DB_PATH"] = db_path
    app = create_app(db_path=db_path, topology_file="")
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=HEADERS
        ) as c:
            r = await c.patch("/v1/devices/revtft", json={"hub_port_path": "1-1.1.1.1"})
            assert r.status_code == 422 and "protected USB path" in r.text
            by_path = "/dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.1.1:1.0"
            r = await c.patch("/v1/devices/revtft", json={"serial_port": by_path})
            assert r.status_code == 422
            r = await c.patch("/v1/devices/revtft", json={"hub_port_path": "1-1.1.1.10"})
            assert r.status_code == 200
            # Web device form: refused too.
            r = await c.post(
                "/ui/devices/revtft",
                data={"host_id": "rpi-hil003", "hub_port_path": "1-1.1.1.1"},
                cookies=COOKIE,
            )
            assert "protected USB path" in r.text
            r = await c.post(
                "/ui/devices",
                data={"id": "sneaky", "host_id": "rpi-hil003", "hub_port_path": "1-1.1.1.1"},
                cookies=COOKIE,
            )
            assert "protected USB path" in r.text
    async with get_db(db_path) as db:
        rows = await (await db.execute("SELECT id, hub_port_path FROM devices")).fetchall()
    assert {r["id"]: r["hub_port_path"] for r in rows} == {"revtft": "1-1.1.1.10"}


async def test_job_gate_refuses_a_device_on_a_protected_path(tmp_path) -> None:
    from hil_controller.hosts.registry import RealHostRegistry, _UnmatchedAdapter

    db_path, topo = await _seeded(tmp_path)
    async with get_db(db_path) as db:
        # A row that predates the guard (written straight to the DB).
        await db.execute("UPDATE devices SET hub_port_path='1-1.1.1.1' WHERE id='revtft'")
        await db.execute(
            "INSERT INTO jobs (id, state, request_json, created_at) VALUES "
            "('j1','queued',?, '2026-12-09T00:00:00Z')",
            (json.dumps({"script": "firmware-bench", "target": {"device_id": "revtft"}}),),
        )
        await db.commit()
    reg = RealHostRegistry(str(topo), db_path)
    await reg.refresh_from_db()
    adapter = await reg.get_adapter("j1")
    assert isinstance(adapter, _UnmatchedAdapter)
    assert "protected USB path" in adapter.reason


async def test_run_stages_refuses_a_stage_port_on_a_protected_path() -> None:
    t = _transport()
    ctx = BenchContext(
        dut_transport=t,
        hub_transport=t,
        flash_serial_port="/dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.1.2:1.0",
        artifact=Artifact(path="/tmp/fw.bin", kind="combined_bin", offset=0),
        device={"id": "revtft", "hub_port_path": "1-1.1.1.2"},
        protected_usb_paths=["1-1.1.1.1"],
    )
    stage = {
        "type": "esptool_rescue",
        "port": "/dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.1.1:1.0",
    }
    with pytest.raises(StageError, match="protected USB path"):
        await run_stages([stage], ctx)
    assert t.exec.await_count == 0


async def test_peers_and_power_plan_skip_protected_paths(tmp_path) -> None:
    db_path, _topo = await _seeded(tmp_path)
    async with get_db(db_path) as db:
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, status, hub_port_path, serial_port) "
            "VALUES ('legacy','rpi-hil003','microcontroller','available','1-1.1.1.1',"
            "'/dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.1.1:1.0')"
        )
        await db.commit()
    peers = await hr.always_on_peers(db_path, "rpi-hil003")
    assert peers == [
        ("/dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.1.2:1.0", "1-1.1.1")
    ]
    plan = await hr.host_power_plan(db_path, "rpi-hil003")
    assert plan.protected_usb_paths == ["1-1.1.1.1"]
    assert all("1.1.1.1:" not in n for n in plan.device_nodes)
    assert plan.derived_hubs == ["1-1.1.1"]


async def test_cascade_never_uhubctls_a_protected_port(no_sleep) -> None:
    t = _transport()
    t.exec = AsyncMock(
        side_effect=lambda argv, **_k: _result(0, "usb1\n1-1\n1-1.1\n1-1.1.1\n")
    )
    refused: list[str] = []
    await hr.cascade_power_up(
        t,
        channels=[],
        uhubctl=[{"hub": "1-1.1.1", "ports": [1, 2]}],
        protected_usb_paths=["1-1.1.1.1"],
        min_passes=1,
        max_passes=1,
        refused=refused,
    )
    uh = [" ".join(c.args[0]) for c in t.exec.call_args_list if "uhubctl" in c.args[0]]
    assert uh == ["sudo -n uhubctl -l 1-1.1.1 -p 2 -a on"]
    assert refused and "1-1.1.1.1" in refused[0]


# --------------------------------------------------------------------------- #
# power_up_host: hub verification, after_channels hooks, no reboot loop
# --------------------------------------------------------------------------- #


class _Host:
    def __init__(self, tree: set[str]) -> None:
        self.tree = tree
        self.calls: list[str] = []

    async def exec(self, argv: list[str], **_kw: Any) -> MagicMock:
        joined = " ".join(argv)
        self.calls.append(joined)
        if argv[:2] == ["ls", "-1"]:
            return _result(0, "\n".join(sorted(self.tree)))
        if argv[:2] == ["test", "-e"]:
            name = argv[2].rsplit("/", 1)[-1]
            return _result(0 if name in self.tree or argv[2] in self.tree else 1)
        return _result(0)


async def test_power_up_fails_when_the_feed_hub_is_dark(no_sleep) -> None:
    host = _Host({"usb1", "1-1", "1-1.1", "1-1.2"})  # 1-1.1.1 (ch0's hub) missing
    result = await hr.power_up_host(
        host,
        channel_nodes=[(4, "/dev/a4"), (1, "/dev/a1"), (0, "/dev/feed")],
        hub_feed_channels=[0],
        power_up={"mode": "cascade", "order": [4, 0, 1], "expect_hubs": ["1-1", "1-1.1"]},
        expect_hubs=["1-1.1.1"],
    )
    assert not result.ok and result.came_back
    assert result.missing_hubs == ["1-1.1.1"]
    assert "1-1.1.1 NOT enumerated" in result.describe()
    assert not any(c.endswith(".sh 0") for c in host.calls)  # ch0 verified, never pressed
    assert not any("turn_off" in c for c in host.calls)


async def test_power_up_ok_and_after_channels_hook_runs_each_pass(no_sleep, monkeypatch) -> None:
    host = _Host({"usb1", "1-1", "1-1.1", "1-1.1.1"})
    seen: list[tuple[str, int]] = []

    async def hook(transport, step, *, host_id, pass_no):
        assert transport is host
        seen.append((step["hub"], pass_no))
        transport.calls.append(f"hook {step['hub']}")

    monkeypatch.setitem(hr.POWER_UP_HOOKS, "test-smart-hub", hook)
    result = await hr.power_up_host(
        host,
        channel_nodes=[(4, "/dev/a4")],
        power_up={
            "mode": "cascade",
            "after_channels": [{"type": "test-smart-hub", "hub": "1-1.1.1"}],
            "expect_hubs": ["1-1.1.1"],
        },
        host_id="rpi-hil003",
    )
    assert result.ok and result.passes == 2
    assert seen == [("1-1.1.1", 1), ("1-1.1.1", 2)]
    # the hook runs after the channel presses of the pass
    assert host.calls.index("hook 1-1.1.1") > host.calls.index("bash -lc ~/turn_on.sh 4")
    statuses = {(h["type"], h["status"]) for h in result.hooks}
    assert ("test-smart-hub", "ok") in statuses


async def test_power_up_fails_when_an_after_channels_step_never_succeeds(no_sleep) -> None:
    # Review #50 H2: a hook error (or a step with no handler) used to be logged
    # and the power-up still reported ok.
    host = _Host({"usb1", "1-1", "1-1.1", "1-1.1.1"})
    result = await hr.power_up_host(
        host,
        channel_nodes=[(4, "/dev/a4")],
        power_up={"mode": "cascade", "after_channels": [{"type": "nope"}], "max_passes": 3},
        host_id="rpi-hil003",
    )
    assert not result.ok and result.came_back
    assert result.failed_hooks == ["nope (skipped: no handler registered)"]
    assert "after_channels step(s) FAILED: nope" in result.describe()
    assert result.passes == 3  # a failing step gets every pass up to max_passes


async def test_power_up_ok_when_a_step_recovers_on_a_later_pass(no_sleep, monkeypatch) -> None:
    host = _Host({"usb1", "1-1", "1-1.1", "1-1.1.1"})

    async def hook(transport, step, *, host_id, pass_no):
        if pass_no == 1:
            raise RuntimeError("hub still booting")

    monkeypatch.setitem(hr.POWER_UP_HOOKS, "flaky-hub", hook)
    result = await hr.power_up_host(
        host,
        channel_nodes=[(4, "/dev/a4")],
        power_up={"mode": "cascade", "after_channels": [{"type": "flaky-hub"}]},
        host_id="rpi-hil003",
    )
    assert result.ok and result.failed_hooks == []
    assert [h["status"] for h in result.hooks] == ["failed: hub still booting", "ok"]
    assert "ok after a retry: flaky-hub" in result.describe()


def test_register_power_up_hook() -> None:
    async def hook(*_a, **_k):
        return None

    try:
        hr.register_power_up_hook("x-test", hook)
        assert hr.POWER_UP_HOOKS["x-test"] is hook
    finally:
        hr.POWER_UP_HOOKS.pop("x-test", None)


async def _wedged_db(tmp_path: Path) -> str:
    db_path = str(tmp_path / "w.db")
    await init_db(db_path)
    async with get_db(db_path) as db:
        await db.execute("INSERT INTO hosts (id, status) VALUES ('rpi-hil003','available')")
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, status) VALUES "
            "('revtft','rpi-hil003','microcontroller','available')"
        )
        await db.commit()
    await hr.mark_host_wedged(db_path, "rpi-hil003", "test")
    return db_path


async def test_reboot_with_dark_hub_does_not_loop(tmp_path) -> None:
    db_path = await _wedged_db(tmp_path)
    calls: list[str] = []

    async def reboot_fn(host_id: str) -> hr.PowerUpResult:
        calls.append(host_id)
        return hr.PowerUpResult(mode="cascade", expected_hubs=["1-1.1.1"],
                                missing_hubs=["1-1.1.1"])

    assert await hr.recover_wedged_hosts(db_path, reboot_fn=reboot_fn, enabled=True) == []
    # not reboot_required any more: the next pass does not reboot again
    assert await hr.recover_wedged_hosts(db_path, reboot_fn=reboot_fn, enabled=True) == []
    assert calls == ["rpi-hil003"]
    async with get_db(db_path) as db:
        host = await (await db.execute("SELECT status FROM hosts")).fetchone()
        dev = await (await db.execute(
            "SELECT status, unavailable_reason FROM devices")).fetchone()
    assert host["status"] == "available"
    assert dev["status"] == "unavailable"
    assert dev["unavailable_reason"].startswith(hr.HUB_DARK_REASON_PREFIX)
    assert "1-1.1.1" in dev["unavailable_reason"]


async def test_reboot_that_never_came_back_stays_flagged(tmp_path) -> None:
    db_path = await _wedged_db(tmp_path)

    async def reboot_fn(_host_id: str) -> bool:
        return False

    await hr.recover_wedged_hosts(db_path, reboot_fn=reboot_fn, enabled=True)
    assert await hr.list_reboot_required_hosts(db_path) == ["rpi-hil003"]


async def test_power_up_api_route_after_manual_reboot(tmp_path, no_sleep) -> None:
    from hil_controller.main import create_app

    db_path = await _wedged_db(tmp_path)
    async with get_db(db_path) as db:
        await db.execute(
            "UPDATE hosts SET transport='ssh', power_up_json=? WHERE id='rpi-hil003'",
            (json.dumps({"mode": "cascade", "order": [4], "expect_hubs": ["1-1.1.1"]}),),
        )
        await db.commit()
    os.environ["HIL_DB_PATH"] = db_path
    app = create_app(db_path=db_path, topology_file="")
    async with app.router.lifespan_context(app):
        host = _Host({"usb1", "1-1", "1-1.1", "1-1.1.1"})
        registry = MagicMock()
        registry.transport_for = MagicMock(return_value=host)
        app.state.host_registry = registry
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=HEADERS
        ) as c:
            r = await c.post("/v1/hosts/rpi-hil003/power-up")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["ok"] is True and body["missing_hubs"] == []
            assert body["recovery"].startswith("host rpi-hil003 recovered")
            assert (await c.post("/v1/hosts/nope/power-up")).status_code == 404
            # dark hub -> ok false (a failure the caller can read), host not looping
            host.tree.discard("1-1.1.1")
            body = (await c.post("/v1/hosts/rpi-hil003/power-up")).json()
            assert body["ok"] is False and body["missing_hubs"] == ["1-1.1.1"]
    assert "bash -lc ~/turn_on.sh 4" in host.calls
    assert await hr.list_reboot_required_hosts(db_path) == []


async def test_power_up_api_refuses_while_jobs_run(tmp_path) -> None:
    from hil_controller.main import create_app

    db_path = await _wedged_db(tmp_path)
    async with get_db(db_path) as db:
        await db.execute("UPDATE hosts SET transport='ssh' WHERE id='rpi-hil003'")
        await db.execute(
            "INSERT INTO jobs (id, state, request_json, created_at, assigned_host) VALUES "
            "('j1','running','{}','2026-12-09T00:00:00Z','rpi-hil003')"
        )
        await db.commit()
    os.environ["HIL_DB_PATH"] = db_path
    app = create_app(db_path=db_path, topology_file="")
    async with app.router.lifespan_context(app):
        app.state.host_registry = MagicMock()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=HEADERS
        ) as c:
            r = await c.post("/v1/hosts/rpi-hil003/power-up")
    assert r.status_code == 409 and "in flight" in r.text


def test_mcp_exposes_power_up_host() -> None:
    text = (SRC / "mcp_server.py").read_text(encoding="utf-8")
    assert "async def power_up_host(host_id: str)" in text
    assert "/power-up" in text


def test_live_topology_rpi_hil003_protects_hub_controller_and_expects_feed_hub() -> None:
    topo = yaml.safe_load(Path("run/topology.yaml").read_text(encoding="utf-8"))
    host = next(h for h in topo["hosts"] if h["id"] == "rpi-hil003")
    assert host["protected_usb_paths"] == ["1-1.1.1.1"]
    assert "1-1.1.1" in host["power_up"]["expect_hubs"]
    assert not host["power_up"].get("pre_off")
    for dev in topo["devices"]:
        if (dev.get("host_id") or dev.get("hub_host_id")) == "rpi-hil003":
            assert device_protected_hit(dev, host["protected_usb_paths"]) is None, dev["id"]


async def test_power_up_after_dark_hub_fixed_clears_the_devices(tmp_path, no_sleep) -> None:
    """Dark hub -> devices keep a hub-dark reason; a later whole power-up clears
    them even though the host is no longer reboot_required."""
    db_path = await _wedged_db(tmp_path)
    dark = hr.PowerUpResult(mode="cascade", expected_hubs=["1-1.1.1"], missing_hubs=["1-1.1.1"])
    await hr.apply_power_up_result(db_path, "rpi-hil003", dark)
    async with get_db(db_path) as db:
        host = await (await db.execute("SELECT status FROM hosts")).fetchone()
    assert host["status"] == "available"
    whole = hr.PowerUpResult(mode="cascade", expected_hubs=["1-1.1.1"])
    await hr.apply_power_up_result(db_path, "rpi-hil003", whole)
    async with get_db(db_path) as db:
        dev = await (await db.execute("SELECT status, unavailable_reason FROM devices")).fetchone()
    assert dev["status"] == "available" and dev["unavailable_reason"] is None


async def test_live_topology_derived_hubs_are_own_host_only(tmp_path) -> None:
    """Seed the real run/topology.yaml: rpi-hil003 expects the ch0-fed hub, and no
    host expects a hub named by a device whose USB lives on another box."""
    db_path = str(tmp_path / "live.db")
    await init_db(db_path)
    await seed_topology(db_path, "run/topology.yaml")
    async with get_db(db_path) as db:
        hosts = [r["id"] for r in await (await db.execute(
            "SELECT id FROM hosts WHERE COALESCE(transport,'ssh') NOT IN "
            "('none','esp-usbip-bridge')")).fetchall()]
        rows = [dict(r) for r in await (await db.execute(
            "SELECT host_id, hub_host_id, hub_port_path FROM devices")).fetchall()]
    for host_id in hosts:
        plan = await hr.host_power_plan(db_path, host_id)
        own = {
            hr.parent_hub_busid(r["hub_port_path"])
            for r in rows
            if (r["hub_host_id"] or r["host_id"]) == host_id and r["hub_port_path"]
        }
        assert set(plan.derived_hubs) <= own, (host_id, plan.derived_hubs)
    plan = await hr.host_power_plan(db_path, "rpi-hil003")
    assert plan.derived_hubs == ["1-1.1.1"]
    assert 0 not in dict(plan.channel_nodes)


async def test_peer_on_another_box_has_no_local_parent(tmp_path) -> None:
    db_path = str(tmp_path / "p.db")
    await init_db(db_path)
    async with get_db(db_path) as db:
        await db.execute("INSERT INTO hosts (id, status) VALUES ('pi','available'),"
                         "('bridge','available')")
        await db.execute(
            "INSERT INTO devices (id, host_id, hub_host_id, kind, status, hub_port_path, "
            "serial_port) VALUES ('d1','pi','bridge','microcontroller','available','1-1.2',"
            "'/dev/ttyACM0')"
        )
        await db.commit()
    assert await hr.always_on_peers(db_path, "pi") == [("/dev/ttyACM0", None)]
    assert (await hr.host_power_plan(db_path, "pi")).derived_hubs == []


async def test_usbip_assign_refuses_a_protected_busid(feed_app) -> None:
    client, app = feed_app
    r = await client.post(
        "/ui/usbip/assign",
        data={"host_id": "rpi-hil003", "busid": "1-1.1.1.1", "device_id": "revtft"},
        cookies=COOKIE,
    )
    assert "protected USB path" in r.text
    async with get_db(app.state.db_path) as db:
        row = await (await db.execute(
            "SELECT hub_port_path FROM devices WHERE id='revtft'")).fetchone()
    assert row["hub_port_path"] == "1-1.1.1.2"


async def test_job_gate_refuses_a_port_override_on_a_protected_path(tmp_path) -> None:
    from hil_controller.hosts.registry import RealHostRegistry, _UnmatchedAdapter

    db_path, topo = await _seeded(tmp_path)
    request = {
        "script": "firmware-bench",
        "target": {"device_id": "revtft"},
        "params": {
            "flash_serial_port": "/dev/serial/by-path/platform-3f980000.usb-usb-0:1.1.1.1:1.0"
        },
    }
    async with get_db(db_path) as db:
        await db.execute(
            "INSERT INTO jobs (id, state, request_json, created_at) VALUES "
            "('j2','queued',?, '2026-12-09T00:00:00Z')",
            (json.dumps(request),),
        )
        await db.commit()
    reg = RealHostRegistry(str(topo), db_path)
    await reg.refresh_from_db()
    adapter = await reg.get_adapter("j2")
    assert isinstance(adapter, _UnmatchedAdapter)
    assert "protected USB path" in adapter.reason
