"""Learned power-control state (review F1 of PR #57).

``devices.power_control_effective``: NULL unknown / 1 verified drop / 0 the OFF
left the device enumerated, written from every path that verifies an OFF, and
read by ``s2_secrets_first: auto``, job teardown and the stage builder.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from hil_controller.adapters.esp_native_usb import has_effective_power_control
from hil_controller.adapters.firmware_bench import soften_power_cycle_after_boot
from hil_controller.adapters.power_verify import (
    PowerOffIneffectiveError,
    await_absent,
    observing_power_off,
    report_power_off,
)
from hil_controller.db.connection import get_db, init_db
from hil_controller.power_learning import (
    learn_power_control,
    learned_power_control,
    record_power_control,
)
from tests.test_power_off_sustained import _Bench, _teardown_adapter

DEV = "mcu-metro"


async def _db(tmp_path, **cols: Any) -> str:
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    async with get_db(db_path) as db:
        await db.execute(
            "INSERT INTO hosts (id, addr, capabilities_json, status) "
            "VALUES ('h', '10.0.0.3', '[]', 'available')"
        )
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, model, capabilities_json, status, pool) "
            "VALUES (?, 'h', 'microcontroller', 'metro_s2', '[]', 'available', 'public')",
            (DEV,),
        )
        if cols:
            sets = ", ".join(f"{k} = ?" for k in cols)
            await db.execute(f"UPDATE devices SET {sets} WHERE id = ?", (*cols.values(), DEV))
        await db.commit()
    return db_path


async def _row(db_path: str) -> dict[str, Any]:
    async with get_db(db_path) as db:
        cur = await db.execute("SELECT * FROM devices WHERE id = ?", (DEV,))
        return dict(await cur.fetchone())


def _ago(**kw: float) -> str:
    return (datetime.now(UTC) - timedelta(**kw)).isoformat()


# --------------------------------------------------------------------------- #
# The value and its readers                                                    #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "want"),
    [(None, None), ("", None), (0, False), (1, True), (True, True), ("false", False), ("1", True)],
)
def test_learned_value_is_tri_state(raw, want):
    assert learned_power_control({"power_control_effective": raw}) is want


def test_learned_ineffective_means_no_effective_power_control():
    base = {"solenoid_channel": 3}
    assert has_effective_power_control(base) is True
    assert has_effective_power_control({**base, "power_control_effective": None}) is True
    assert has_effective_power_control({**base, "power_control_effective": 1}) is True
    assert has_effective_power_control({**base, "power_control_effective": 0}) is False
    # require_power_drop is untouched and still means what it says
    assert has_effective_power_control({**base, "require_power_drop": 0}) is False


async def test_s2_secrets_first_auto_engages_on_a_learned_ineffective_s2(tmp_path):
    from tests.test_firmware_bench import _adapter

    a = _adapter(tmp_path)
    a.device = {
        "id": DEV, "chip": "esp32s2", "solenoid_channel": 3,
        "usb": {"vid": "239a", "pid": "80df"},
    }
    stages = [
        {"type": "enter_bootloader", "entry": "native_usb"},
        {"type": "flash", "after": "watchdog_reset"},
        {"type": "write_secrets_msc"},
    ]
    a.params = {"esptool_chip": "esp32s2"}
    assert a._s2_secrets_first_wanted(stages) is False  # unknown: the switch may work
    a.device["power_control_effective"] = 0
    assert a._s2_secrets_first_wanted(stages) is True
    a.params["s2_secrets_first"] = "false"
    assert a._s2_secrets_first_wanted(stages) is False


def test_trailing_power_cycle_softened_only_when_learned_ineffective():
    stages = [
        {"type": "enter_bootloader", "entry": "native_usb"},
        {"type": "flash", "erase_all": True, "after": "watchdog_reset"},
        {"type": "power_cycle"},
        {"type": "power_cycle"},  # not right after a booting write: kept strict
    ]
    same, notes = soften_power_cycle_after_boot(stages, {"power_control_effective": 1})
    assert same == stages and notes == []
    out, notes = soften_power_cycle_after_boot(stages, {"id": DEV, "power_control_effective": 0})
    assert out[2]["require_power_drop"] is False
    assert "require_power_drop" not in out[3]
    assert len(notes) == 1 and "learned ineffective" in notes[0]
    assert "require_power_drop" not in stages[2]  # input not mutated
    # a no_reset flash does not boot the app: the cycle is the reboot, kept strict
    keep = [{"type": "flash", "after": "no_reset"}, {"type": "power_cycle"}]
    assert soften_power_cycle_after_boot(keep, {"power_control_effective": 0})[1] == []
    # an explicit stage value wins
    pinned = [{"type": "flash"}, {"type": "power_cycle", "require_power_drop": True}]
    assert soften_power_cycle_after_boot(pinned, {"power_control_effective": 0})[1] == []


# --------------------------------------------------------------------------- #
# Observations                                                                 #
# --------------------------------------------------------------------------- #


async def test_outcomes_reach_the_observer_and_nothing_without_one():
    seen: list[tuple[bool, str]] = []
    states = iter([True, False, False, False, False, False, False, False, False, False, False])

    async def present() -> bool:
        return next(states, False)

    report_power_off(True)  # no observer: a no-op
    with observing_power_off(lambda ok, d: seen.append((ok, d))):
        assert await await_absent(present, timeout_s=2, poll_s=0.5, confirm_s=1)
        PowerOffIneffectiveError(device="d", backend="solenoid ch 2", timeout_s=10)
        with observing_power_off(None):  # masked (a port that is not this device's)
            report_power_off(True)
    assert [ok for ok, _ in seen] == [True, False]
    PowerOffIneffectiveError(device="d", backend="b", timeout_s=1)  # observer gone
    assert len(seen) == 2


async def test_unknown_to_false_to_true_and_clear(tmp_path):
    db_path = await _db(tmp_path)
    assert (await _row(db_path))["power_control_effective"] is None
    async with learn_power_control(db_path, DEV, source="test"):
        report_power_off(True)
        report_power_off(False, "still enumerated")  # the last one wins
    row = await _row(db_path)
    assert row["power_control_effective"] == 0
    assert row["power_control_checked_at"] and "OFF had no effect" in row["power_control_reason"]
    async with learn_power_control(db_path, DEV, source="test"):
        report_power_off(True, "gone")
    assert (await _row(db_path))["power_control_effective"] == 1
    # a region that observes nothing (an unverifiable OFF) leaves the value alone
    async with learn_power_control(db_path, DEV, source="test"):
        pass
    assert (await _row(db_path))["power_control_effective"] == 1
    await record_power_control(db_path, DEV, None)
    row = await _row(db_path)
    assert row["power_control_effective"] is None and row["power_control_checked_at"] is None


async def test_written_even_when_the_region_raises(tmp_path):
    db_path = await _db(tmp_path)
    with pytest.raises(PowerOffIneffectiveError):
        async with learn_power_control(db_path, DEV, source="job stage"):
            raise PowerOffIneffectiveError(device=DEV, backend="solenoid ch 3", timeout_s=10)
    assert (await _row(db_path))["power_control_effective"] == 0


async def test_stage_drops_count_only_while_the_broker_is_up(tmp_path):
    from hil_controller.adapters import bench_stages as bs

    db_path = await _db(tmp_path)
    ctx = bs.BenchContext(dut_transport=None, hub_transport=None, flash_serial_port="/dev/x")
    ctx.db_path = db_path
    ctx.device = {"id": DEV}

    async def _drop(_stage, _ctx) -> None:
        report_power_off(True, "gone")

    bs.STAGE_HANDLERS["_test_drop"] = _drop
    try:
        await bs.run_stages([{"type": "_test_drop"}], ctx)
        assert (await _row(db_path))["power_control_effective"] is None  # no broker yet
        ctx.protomq_port = 1884
        await bs.run_stages([{"type": "_test_drop"}], ctx)
        assert (await _row(db_path))["power_control_effective"] == 1
    finally:
        del bs.STAGE_HANDLERS["_test_drop"]


async def test_power_cycle_stage_ineffective_is_learned(tmp_path):
    from hil_controller.adapters import bench_stages as bs

    db_path = await _db(tmp_path)
    bench = _Bench(effective=False)
    ctx = bs.BenchContext(dut_transport=bench, hub_transport=bench, flash_serial_port="/dev/x")
    ctx.db_path = db_path
    ctx.device = {"id": DEV, "solenoid_channel": 2, "serial_port": "/dev/x"}
    with pytest.raises(bs.StageError):
        await bs.run_stages([{"type": "power_cycle"}], ctx)
    assert (await _row(db_path))["power_control_effective"] == 0


# --------------------------------------------------------------------------- #
# Teardown                                                                     #
# --------------------------------------------------------------------------- #


async def test_fresh_ineffective_on_an_unknown_board_flags_it_once(tmp_path):
    db_path = await _db(tmp_path)
    adapter, _sink, events = _teardown_adapter(_Bench(effective=False), db_path=db_path)
    await adapter._power_off_dut()
    row = await _row(db_path)
    assert row["status"] == "unavailable"
    assert row["unavailable_reason"].startswith("power_control_ineffective")
    assert row["power_control_effective"] == 0
    assert events[0][1]["device_flagged"] is True and events[0][1]["known_ineffective"] is False
    # release() and cleanup() both tear down: the OFF runs once
    await adapter._power_off_dut()
    assert len(events) == 1


async def test_fresh_ineffective_on_a_board_learned_effective_flags_it(tmp_path):
    db_path = await _db(tmp_path, power_control_effective=1, power_control_checked_at=_ago(days=1))
    adapter, _sink, events = _teardown_adapter(_Bench(effective=False), db_path=db_path)
    adapter.device["power_control_effective"] = 1
    await adapter._power_off_dut()
    row = await _row(db_path)
    assert row["status"] == "unavailable" and row["power_control_effective"] == 0
    assert events[0][1]["device_flagged"] is True


async def test_known_ineffective_board_skips_the_off_and_stays_available(tmp_path):
    db_path = await _db(tmp_path, power_control_effective=0, power_control_checked_at=_ago(hours=2))
    bench = _Bench(effective=False)
    adapter, sink, events = _teardown_adapter(bench, db_path=db_path)
    adapter.device.update(power_control_effective=0, power_control_checked_at=_ago(hours=2))
    await adapter._power_off_dut()
    assert bench.presses() == []  # no pointless OFF
    assert [k for k, _ in events] == ["power_off_skipped"]
    assert any("known ineffective" in m for m in sink)
    row = await _row(db_path)
    assert row["status"] == "available" and row["power_control_effective"] == 0


async def test_forced_off_on_a_known_ineffective_board_logs_but_does_not_flag(tmp_path):
    db_path = await _db(tmp_path, power_control_effective=0, power_control_checked_at=_ago(hours=2))
    bench = _Bench(effective=False)
    adapter, sink, events = _teardown_adapter(bench, db_path=db_path)
    adapter.device.update(power_control_effective=0, power_control_checked_at=_ago(hours=2))
    adapter.params = {"teardown_power_off": "force"}
    await adapter._power_off_dut()
    assert bench.presses()  # the OFF was tried
    assert [k for k, _ in events] == ["power_control_ineffective"]
    assert events[0][1]["device_flagged"] is False and events[0][1]["known_ineffective"] is True
    assert any("not flagged unavailable again" in m for m in sink)
    row = await _row(db_path)
    assert row["status"] == "available" and row["power_control_effective"] == 0


async def test_stale_ineffective_is_retested_and_a_verified_off_flips_it_back(tmp_path):
    db_path = await _db(tmp_path, power_control_effective=0, power_control_checked_at=_ago(days=8))
    bench = _Bench(effective=True)  # the switch was repaired
    adapter, sink, events = _teardown_adapter(bench, db_path=db_path)
    adapter.device.update(power_control_effective=0, power_control_checked_at=_ago(days=8))
    await adapter._power_off_dut()
    assert events == []
    assert any("verified off" in m for m in sink)
    row = await _row(db_path)
    assert row["power_control_effective"] == 1 and row["status"] == "available"
    assert "verified drop" in row["power_control_reason"]


# --------------------------------------------------------------------------- #
# API, targets, export                                                         #
# --------------------------------------------------------------------------- #


async def test_api_shows_and_clears_the_learned_state(app, authed_client):
    db_path = app.state.db_path
    async with get_db(db_path) as db:
        await db.execute(
            "INSERT OR IGNORE INTO hosts (id, addr, capabilities_json, status) "
            "VALUES ('h', '10.0.0.3', '[]', 'available')"
        )
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, model, capabilities_json, status, pool) "
            "VALUES (?, 'h', 'microcontroller', 'metro_s2', '[]', 'available', 'public')",
            (DEV,),
        )
        await db.commit()
    await record_power_control(db_path, DEV, False, "job teardown: OFF had no effect")

    detail = (await authed_client.get(f"/v1/devices/{DEV}")).json()
    assert detail["power_control_effective"] is False
    assert detail["power_control_checked_at"] and "teardown" in detail["power_control_reason"]
    listed = (await authed_client.get("/v1/devices")).json()
    assert [d["power_control_effective"] for d in listed if d["id"] == DEV] == [False]
    targets = (await authed_client.get("/v1/targets")).json()
    rec = next(t for t in targets["targets"] if t["device_id"] == DEV)
    assert rec["power_control_effective"] is False and rec["available"] is True

    r = await authed_client.patch(f"/v1/devices/{DEV}", json={"power_control_effective": None})
    assert r.status_code == 200, r.text
    assert r.json()["power_control_effective"] is None
    assert r.json()["power_control_checked_at"] is None
    # require_power_drop untouched by any of it
    assert r.json()["require_power_drop"] is True


async def test_learned_state_is_not_exported_to_the_topology(tmp_path):
    from hil_controller.topology.export import build_export_yaml

    db_path = await _db(tmp_path, power_control_effective=0, power_control_checked_at=_ago(hours=1))
    text = await build_export_yaml(db_path)
    assert "power_control_effective" not in text
    assert "power_control_checked_at" not in text
