"""PR #53 review fixes: sustained absence, honest bulk OFF, per-device opt-out.

- H1: one absent poll is not "power dropped". A board that blips off the bus
  (watchdog reset) or boot-loops must not turn a dead switch into a verified
  OFF; presence is sampled after the normalising presses; the DUT must still be
  gone right before the ON.
- H2: ``all_off`` sends only the long OFF press, skips feeds and protected
  devices, and reports per channel.
- M2-M5 and the lows (hold floor, um-hub backfeed wording, device-level
  ``require_power_drop``, teardown event + flag, restore errors, bank-B pulse).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from hil_controller.adapters.power_verify import (
    POWER_BACKFEED_SUSPECTED,
    PowerBackfeedSuspectedError,
    PowerOffIneffectiveError,
    await_absent,
    presence_during,
    resolve_require_power_drop,
    restore_after_ineffective,
)
from hil_controller.adapters.solenoid_hub import (
    SolenoidHubAdapter,
    SolenoidHubError,
    SolenoidTiming,
)

NODE = "/dev/serial/by-path/platform-usb-0:1.1.3:1.0"


def _seq(values: list[bool], then: bool) -> Iterator[bool]:
    yield from values
    while True:
        yield then


def _presence(values: list[bool], then: bool):
    it = _seq(values, then)
    calls: list[int] = []

    async def present() -> bool:
        calls.append(1)
        return next(it)

    present.calls = calls  # type: ignore[attr-defined]
    return present


# --------------------------------------------------------------------------- #
# H1: await_absent / presence_during                                           #
# --------------------------------------------------------------------------- #


async def test_await_absent_needs_absence_spanning_confirm_window() -> None:
    # poll 0.5 s, confirm 4 s -> 9 consecutive absent polls (8 intervals = 4 s)
    present = _presence([True, True], then=False)
    assert await await_absent(present, timeout_s=10, poll_s=0.5, confirm_s=4.0) is True
    assert len(present.calls) == 2 + 9  # type: ignore[attr-defined]


async def test_await_absent_blip_and_return_is_not_gone() -> None:
    # A native-USB board resetting on its own: off the bus for one poll, then back.
    present = _presence([True, True, False, True], then=True)
    assert await await_absent(present, timeout_s=10, poll_s=0.5, confirm_s=4.0) is False


async def test_await_absent_boot_loop_is_not_gone() -> None:
    # Re-enumerates every few seconds: 2 s gone, 3 s back, forever.
    pattern = ([False] * 4 + [True] * 6) * 20
    present = _presence(pattern, then=True)
    assert await await_absent(present, timeout_s=10, poll_s=0.5, confirm_s=4.0) is False


async def test_await_absent_confirm_may_run_past_the_window() -> None:
    # Gone only at the last poll of the 10 s window: confirmation continues.
    present = _presence([True] * 20, then=False)
    assert await await_absent(present, timeout_s=10, poll_s=0.5, confirm_s=4.0) is True
    # never gone within the window: no confirmation is started afterwards
    late = _presence([True] * 21, then=False)
    assert await await_absent(late, timeout_s=10, poll_s=0.5, confirm_s=4.0) is False


async def test_await_absent_probe_error_resets_the_streak() -> None:
    it = _seq([True, False, False, False], then=False)
    n = {"i": 0}

    async def present() -> bool:
        n["i"] += 1
        if n["i"] == 4:
            raise RuntimeError("ssh dropped")
        return next(it)

    assert await await_absent(present, timeout_s=10, poll_s=0.5, confirm_s=1.0) is True
    assert n["i"] == 4 + 3  # streak restarted after the error


async def test_presence_during_sees_a_board_mid_reset_and_handles_errors() -> None:
    assert await presence_during(_presence([False, False], then=True), window_s=3) is True
    assert await presence_during(_presence([], then=False), window_s=3) is False

    async def broken() -> bool:
        raise RuntimeError("ssh")

    assert await presence_during(broken, window_s=3) is None


def test_resolve_require_power_drop_precedence() -> None:
    assert resolve_require_power_drop(None, None) is True
    assert resolve_require_power_drop({}, {"require_power_drop": None}) is True
    assert resolve_require_power_drop({}, {"require_power_drop": 0}) is False
    assert resolve_require_power_drop({"require_power_drop": True}, {"require_power_drop": 0})
    assert not resolve_require_power_drop({"require_power_drop": False}, {})


async def test_restore_failure_keeps_the_ineffective_error() -> None:
    err = PowerOffIneffectiveError(device="d", backend="solenoid ch 2", timeout_s=10)

    async def restore() -> None:
        raise SolenoidHubError("i2c gone")

    with pytest.raises(PowerOffIneffectiveError) as info:
        await restore_after_ineffective(restore, err)
    assert "power restore to ON FAILED (i2c gone)" in str(info.value)
    assert "power-off had no effect on d" in str(info.value)
    assert isinstance(info.value.__cause__, SolenoidHubError)


# --------------------------------------------------------------------------- #
# Bench simulation                                                             #
# --------------------------------------------------------------------------- #


class _Bench:
    """DUT host + its solenoid hub. ``effective``: a long press drops the port.

    ``node`` (optional) overrides what ``test -e`` sees, per call, to model a
    board that resets on its own whatever the power does.
    """

    def __init__(
        self,
        *,
        effective: bool,
        powered: bool = True,
        node: Iterator[bool] | None = None,
        fail_short_after_long: bool = False,
    ) -> None:
        self.effective = effective
        self.powered = powered
        self.node = node
        self.fail_short_after_long = fail_short_after_long
        self.long_sent = False
        self.calls: list[list[str]] = []

    async def exec(self, argv: list[str], **_kw: object) -> MagicMock:
        self.calls.append(list(argv))
        r = MagicMock()
        r.stdout = r.stderr = ""
        r.exit_status = 0
        if len(argv) > 2 and argv[2] == "port_on":
            long = "--on-duration" in argv and float(argv[argv.index("--on-duration") + 1]) >= 1
            if long:
                self.long_sent = True
            elif self.fail_short_after_long and self.long_sent:
                r.exit_status = 1
                r.stderr = "i2c write failed"
                return r
            if long and self.effective:
                self.powered = False
            elif not long:
                self.powered = True
        elif argv[:2] == ["test", "-e"]:
            up = next(self.node) if self.node is not None else self.powered
            r.exit_status = 0 if up else 1
        return r

    def presses(self) -> list[list[str]]:
        return [a[2:] for a in self.calls if len(a) > 2 and a[2] in ("port_on", "port_off")]

    async def present(self) -> bool:
        return (await self.exec(["test", "-e", NODE])).exit_status == 0


def _ctx(bench: _Bench, lines: list[str], device: dict | None = None, **kw):
    from hil_controller.adapters.bench_stages import BenchContext

    ctx = BenchContext(
        dut_transport=bench,
        hub_transport=bench,
        flash_serial_port=NODE,
        device=device or {"id": "mcu-metro", "solenoid_channel": 2},
        emit=lines.append,
        **kw,
    )
    ctx.log_serial_port = NODE
    return ctx


# --------------------------------------------------------------------------- #
# H1 through the stages                                                        #
# --------------------------------------------------------------------------- #


async def test_power_cycle_blip_and_return_with_dead_solenoid_fails() -> None:
    """The review's race: a dead switch + a board that drops off for one poll."""
    from hil_controller.adapters.bench_stages import PowerControlIneffectiveError, run_stages

    # present during the pre-OFF sample, then one absent poll, then back for good
    bench = _Bench(effective=False, node=_seq([True, False], then=True))
    lines: list[str] = []
    with pytest.raises(PowerControlIneffectiveError, match="power-off had no effect on mcu-metro"):
        await run_stages([{"type": "power_cycle", "settle_s": 0}], _ctx(bench, lines))
    # restored with two short presses
    assert bench.presses()[-2:] == [["port_on", "2"], ["port_on", "2"]]


async def test_power_cycle_boot_looping_board_with_dead_solenoid_fails() -> None:
    from hil_controller.adapters.bench_stages import PowerControlIneffectiveError, run_stages

    loop = ([True] * 5 + [False] * 4) * 50  # 2.5 s up, 2 s down, forever
    bench = _Bench(effective=False, node=_seq(loop, then=True))
    lines: list[str] = []
    with pytest.raises(PowerControlIneffectiveError):
        await run_stages([{"type": "power_cycle", "settle_s": 0}], _ctx(bench, lines))


async def test_power_cycle_gone_then_back_before_on_fails() -> None:
    """Dropped and stayed gone 4 s, but back on the bus before the ON press."""
    from hil_controller.adapters.bench_stages import PowerControlIneffectiveError, run_stages

    # sample: present; then 9 absent polls (verified); then present at the re-check
    bench = _Bench(effective=True, node=_seq([True] + [False] * 9 + [True], then=True))
    lines: list[str] = []
    with pytest.raises(PowerControlIneffectiveError, match="back on the bus before the ON"):
        await run_stages([{"type": "power_cycle", "settle_s": 0}], _ctx(bench, lines))
    assert bench.presses()[-2:] == [["port_on", "2"], ["port_on", "2"]]


async def test_power_cycle_samples_presence_after_the_normalising_presses() -> None:
    """A port that was OFF: the normalising ON brings the DUT up, so the OFF is
    still verified (sampling before the presses would have skipped it)."""
    from hil_controller.adapters.bench_stages import run_stages

    bench = _Bench(effective=True, powered=False)
    lines: list[str] = []
    await run_stages([{"type": "power_cycle", "settle_s": 0}], _ctx(bench, lines))
    assert any("device disappeared after power-off and stayed gone" in ln for ln in lines)
    first_probe = next(i for i, a in enumerate(bench.calls) if a[:2] == ["test", "-e"])
    shorts_before = [a for a in bench.calls[:first_probe] if len(a) > 2 and a[2] == "port_on"]
    assert len(shorts_before) == 2  # both normalising presses came first


async def test_absent_before_the_off_is_logged_in_recovery() -> None:
    from hil_controller.adapters.bench_stages import _hub_power_cycle

    bench = _Bench(effective=True, node=_seq([], then=False))
    lines: list[str] = []
    await _hub_power_cycle(_ctx(bench, lines), None, off_s=None, settle_s=0, stage={})
    assert any("absent before the OFF" in ln and "cannot be verified" in ln for ln in lines)


async def test_restore_on_failure_does_not_mask_the_ineffective_error() -> None:
    from hil_controller.adapters.bench_stages import PowerControlIneffectiveError, run_stages

    bench = _Bench(effective=False, fail_short_after_long=True)
    lines: list[str] = []
    with pytest.raises(PowerControlIneffectiveError) as info:
        await run_stages([{"type": "power_cycle", "settle_s": 0}], _ctx(bench, lines))
    msg = str(info.value)
    assert msg.startswith("power-off had no effect on mcu-metro")
    assert "power restore to ON FAILED" in msg


# --------------------------------------------------------------------------- #
# M2: the host hold is a floor                                                 #
# --------------------------------------------------------------------------- #


async def test_stage_off_s_cannot_shorten_the_host_hold() -> None:
    from hil_controller.adapters.bench_stages import run_stages

    bench = _Bench(effective=True)
    lines: list[str] = []
    ctx = _ctx(bench, lines, solenoid_timing=SolenoidTiming(off_hold_s=4.5))
    await run_stages([{"type": "power_cycle", "settle_s": 0, "off_s": 1.0}], ctx)
    longs = [p for p in bench.presses() if "--on-duration" in p]
    assert longs == [["port_on", "2", "--on-duration", "4.5"]]
    assert any("below this host's OFF hold 4.5s" in ln for ln in lines)
    bench2 = _Bench(effective=True)
    await run_stages(
        [{"type": "power_cycle", "settle_s": 0, "off_s": 6.0}],
        _ctx(bench2, [], solenoid_timing=SolenoidTiming(off_hold_s=4.5)),
    )
    assert ["port_on", "2", "--on-duration", "6.0"] in bench2.presses()


async def test_recovery_cycle_uses_the_host_hold() -> None:
    from hil_controller.adapters.bench_stages import _recover_download_via_hub

    class _Flasher:
        async def force_download_via_reset(self, **_kw: object) -> bool:
            return True

    bench = _Bench(effective=True)
    lines: list[str] = []
    ctx = _ctx(bench, lines, solenoid_timing=SolenoidTiming(off_hold_s=5.0))
    ctx.make_flasher = lambda _w: _Flasher()  # type: ignore[method-assign,assignment,return-value]
    await _recover_download_via_hub({}, ctx, reason="touch failed")
    assert [p for p in bench.presses() if "--on-duration" in p] == [
        ["port_on", "2", "--on-duration", "5.0"]
    ]


# --------------------------------------------------------------------------- #
# L5: bank B keeps the CLI default pulse                                       #
# --------------------------------------------------------------------------- #


async def test_on_press_s_never_reaches_bank_b() -> None:
    bench = _Bench(effective=True)
    hub = SolenoidHubAdapter(transport=bench, timing=SolenoidTiming(on_press_s=0.4))
    await hub.bootsel_entry(power_channel=2, bootsel_channel=10)
    presses = bench.presses()
    assert presses[0] == ["port_on", "10"]  # BOOTSEL hold: plain CLI pulse
    assert ["port_on", "2", "--on-duration", "0.4"] in presses  # bank A uses the host's
    assert all(p[:2] != ["port_on", "10"] or len(p) == 2 for p in presses)


# --------------------------------------------------------------------------- #
# H2: all_off                                                                  #
# --------------------------------------------------------------------------- #


async def test_all_off_sends_only_long_presses_and_reports_per_channel() -> None:
    bench = _Bench(effective=True)
    hub = SolenoidHubAdapter(transport=bench, hub_feed_channels=[0])

    async def gone_after_off() -> bool:
        return bench.powered

    dead = _presence([], then=True)  # ch 4: still there after the OFF
    results = await hub.all_off(
        skip={3: "device on a protected USB path"},
        presence={2: gone_after_off, 4: dead},
    )
    presses = bench.presses()
    # no ON press anywhere, one long press per channel, feeds + skip untouched
    assert all("--on-duration" in p for p in presses)
    assert [p[1] for p in presses] == ["1", "2", "4", "5", "6", "7"]
    by_ch = {r.channel: r.status for r in results}
    assert by_ch[0] == "skipped" and by_ch[3] == "skipped"
    assert by_ch[2] == "verified"
    assert by_ch[4] == "not_verified"
    assert by_ch[1] == "no_device"


async def test_all_off_has_no_automatic_caller() -> None:
    """learn-usb switches only the device's own channel now."""
    import inspect

    from hil_controller.adapters import usb_fingerprint

    src = inspect.getsource(usb_fingerprint.UsbFingerprintAdapter.learn)
    assert "all_off(" not in src


async def test_web_all_off_reports_honestly_and_skips_protected(tmp_path) -> None:
    import os

    from httpx import ASGITransport, AsyncClient

    from hil_controller.db.connection import get_db
    from hil_controller.main import create_app

    db_file = str(tmp_path / "web.db")
    os.environ["HIL_DB_PATH"] = db_file
    app = create_app(db_path=db_file)
    bench = _Bench(effective=False)
    async with app.router.lifespan_context(app):
        async with get_db(db_file) as db:
            await db.execute(
                "INSERT INTO hosts (id, addr, capabilities_json, status, "
                "hub_feed_channels_json, protected_usb_paths_json) VALUES "
                "('rpi-hil003', '10.0.0.3', '[]', 'available', '[0]', '[\"1-1.4\"]')"
            )
            for dev, ch, path in (("mcu-a", 2, "1-1.2"), ("mcu-p", 3, "1-1.4")):
                await db.execute(
                    "INSERT INTO devices (id, host_id, kind, serial_port, solenoid_channel, "
                    "hub_port_path, capabilities_json, status, pool) VALUES "
                    "(?, 'rpi-hil003', 'microcontroller', ?, ?, ?, '[]', 'available', 'public')",
                    (dev, NODE, ch, path),
                )
            await db.commit()
        registry = MagicMock()
        registry.transport_for = MagicMock(return_value=bench)
        app.state.host_registry = registry
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            cookies={"hil_token": "test-token-for-ci"},
        ) as c:
            r = await c.post("/ui/hosts/rpi-hil003/solenoid/all-off")
            assert "All channels OFF" not in r.text
            assert "did not switch off" in r.text and "ch 2" in r.text
            assert "protected" in r.text
            pressed = {p[1] for p in bench.presses()}
            assert "0" not in pressed and "3" not in pressed
            assert all("--on-duration" in p for p in bench.presses())
            # the per-channel route refuses the protected device's channel too
            r = await c.post("/ui/hosts/rpi-hil003/solenoid/ch/3/off")
            assert "refused" in r.text


# --------------------------------------------------------------------------- #
# M3: um-hub backfeed                                                          #
# --------------------------------------------------------------------------- #


def test_backfeed_error_has_its_own_code_and_wording() -> None:
    err = PowerBackfeedSuspectedError(device="mcu-qtpy", backend="um-hub port 3", timeout_s=10)
    assert isinstance(err, PowerOffIneffectiveError)
    assert err.code == POWER_BACKFEED_SUSPECTED == "power_backfeed_suspected"
    assert str(err).startswith("um-hub port reported off but mcu-qtpy still enumerated")
    assert "back-powered or wrong port mapping" in str(err)
    assert "not a test verdict" in str(err)


async def test_um_hub_power_cycle_raises_backfeed_and_restores() -> None:
    from hil_controller.adapters.um_smart_hub import UmHubPortPower

    hub = UmHubPortPower(MagicMock(base_url="http://hub"), 3)
    calls: list[str] = []

    async def off() -> None:
        calls.append("off")

    async def on() -> None:
        calls.append("on")

    hub.off = off  # type: ignore[method-assign]
    hub.on = on  # type: ignore[method-assign]
    with pytest.raises(PowerBackfeedSuspectedError):
        await hub.power_cycle(
            off_s=0, settle_s=0, present=_presence([], then=True), require_power_drop=True,
            device="mcu-qtpy",
        )
    assert calls == ["off", "on"]


# --------------------------------------------------------------------------- #
# M4: device-level require_power_drop                                          #
# --------------------------------------------------------------------------- #

TOPO = """\
hosts:
  - id: rpi-hil003
    addr: 10.0.0.3
devices:
  - id: mcu-backpowered
    host_id: rpi-hil003
    kind: microcontroller
    model: metro
    require_power_drop: false
  - id: mcu-plain
    host_id: rpi-hil003
    kind: microcontroller
    model: metro
"""


async def test_require_power_drop_round_trips_topology_db_export_drift(tmp_path) -> None:
    from hil_controller.db.connection import get_db, init_db
    from hil_controller.topology.drift import topology_drift
    from hil_controller.topology.export import build_export_dict
    from hil_controller.topology.seeder import seed_topology

    topo = tmp_path / "topology.yaml"
    topo.write_text(TOPO)
    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    await seed_topology(db_path, str(topo))
    async with get_db(db_path) as db:
        rows = {
            r["id"]: r["require_power_drop"]
            for r in await (await db.execute("SELECT id, require_power_drop FROM devices"))
            .fetchall()
        }
    assert rows == {"mcu-backpowered": 0, "mcu-plain": None}
    devices = {d["id"]: d for d in (await build_export_dict(db_path))["devices"]}
    assert devices["mcu-backpowered"]["require_power_drop"] is False
    assert "require_power_drop" not in devices["mcu-plain"]
    assert (await topology_drift(db_path, str(topo)))["items"] == []
    async with get_db(db_path) as db:
        await db.execute("UPDATE devices SET require_power_drop=1 WHERE id='mcu-plain'")
        await db.commit()
    assert (await topology_drift(db_path, str(topo)))["items"] == []  # true == unset
    async with get_db(db_path) as db:
        await db.execute("UPDATE devices SET require_power_drop=0 WHERE id='mcu-plain'")
        await db.commit()
    drift = await topology_drift(db_path, str(topo))
    assert [i["id"] for i in drift["items"]] == ["mcu-plain"]
    assert "require_power_drop" in drift["items"][0]["fields"]

    # POST /v1/topology/save writes the DB value back to the YAML
    from ruamel.yaml import YAML

    from hil_controller.topology.save import merge_into

    yaml = YAML()
    doc = yaml.load(TOPO)
    merge_into(doc, await build_export_dict(db_path))
    by_id = {d["id"]: d for d in doc["devices"]}
    assert by_id["mcu-plain"]["require_power_drop"] is False
    assert by_id["mcu-backpowered"]["require_power_drop"] is False


async def test_require_power_drop_patch_round_trip(tmp_path) -> None:
    import os

    from httpx import ASGITransport, AsyncClient

    from hil_controller.db.connection import get_db
    from hil_controller.main import create_app

    db_file = str(tmp_path / "api.db")
    os.environ["HIL_DB_PATH"] = db_file
    app = create_app(db_path=db_file)
    async with app.router.lifespan_context(app):
        async with get_db(db_file) as db:
            await db.execute(
                "INSERT INTO hosts (id, addr, capabilities_json, status) "
                "VALUES ('h', '10.0.0.3', '[]', 'available')"
            )
            await db.execute(
                "INSERT INTO devices (id, host_id, kind, capabilities_json, status, pool) "
                "VALUES ('d', 'h', 'microcontroller', '[]', 'available', 'public')"
            )
            await db.commit()
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer test-token-for-ci"},
        ) as c:
            assert (await c.get("/v1/devices/d")).json()["require_power_drop"] is True
            r = await c.patch("/v1/devices/d", json={"require_power_drop": False})
            assert r.status_code == 200, r.text
            assert r.json()["require_power_drop"] is False
            assert (await c.get("/v1/devices/d")).json()["require_power_drop"] is False
            r = await c.patch("/v1/devices/d", json={"require_power_drop": None})
            assert r.json()["require_power_drop"] is True


async def test_device_flag_makes_the_stage_only_log_and_stage_key_wins() -> None:
    from hil_controller.adapters.bench_stages import PowerControlIneffectiveError, run_stages

    device = {"id": "mcu-bp", "solenoid_channel": 2, "require_power_drop": 0}
    bench = _Bench(effective=False)
    lines: list[str] = []
    await run_stages([{"type": "power_cycle", "settle_s": 0}], _ctx(bench, lines, device))
    assert any("require_power_drop=false" in ln for ln in lines)
    with pytest.raises(PowerControlIneffectiveError):
        await run_stages(
            [{"type": "power_cycle", "settle_s": 0, "require_power_drop": True}],
            _ctx(_Bench(effective=False), [], device),
        )


async def test_device_flag_honoured_by_manual_power() -> None:
    from hil_controller.device_power import DevicePower

    bench = _Bench(effective=False)
    power = DevicePower(
        "solenoid", "solenoid ch 2 on h", "mcu-bp", SolenoidHubAdapter(transport=bench), 2,
        present=bench.present, require_power_drop=False,
    )
    note = await power.act("off")
    assert "require_power_drop=false" in note
    assert bench.presses()[-1] == ["port_on", "2", "--on-duration", "3.0"]  # left as sent


async def test_device_flag_honoured_by_probe_and_bring_up(monkeypatch) -> None:
    import hil_controller.host_recovery as hr

    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(hr.asyncio, "sleep", _instant)

    class _Host:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.powered = False

        async def exec(self, argv: list[str], **_kw: object) -> MagicMock:
            joined = " ".join(argv)
            self.calls.append(joined)
            r = MagicMock()
            r.stdout = r.stderr = ""
            r.exit_status = 0
            if "turn_on.sh" in joined:
                self.powered = True
            elif argv[:2] == ["test", "-e"]:
                r.exit_status = 0 if self.powered else 1
            return r

    host = _Host()
    device = {
        "id": "mcu-bp", "host_id": "h", "serial_port": "/dev/x", "solenoid_channel": 2,
        "require_power_drop": 0,
    }
    assert await hr.probe_device_presence(device, lambda _h: host) == (True, None)
    assert [c for c in host.calls if "turn_o" in c] == [
        "bash -lc ~/turn_on.sh 2",
        "bash -lc ~/turn_off.sh 2",  # sent, not verified, no restore
    ]
    host2 = _Host()
    res = await hr.power_up_host(
        host2, channel_nodes=[(2, "/dev/x")], poll_s=1, channel_settle_s=2,
        unverified_off_channels=[2],
    )
    assert res.power_off_ineffective == []
    assert [c for c in host2.calls if "turn_o" in c][-1] == "bash -lc ~/turn_off.sh 2"


# --------------------------------------------------------------------------- #
# M5: teardown                                                                 #
# --------------------------------------------------------------------------- #


def _teardown_adapter(bench, *, db_path: str | None = None):
    from hil_controller.adapters.firmware_bench import FirmwareBenchAdapter

    sink: list[str] = []
    events: list[tuple[str, dict]] = []
    adapter = FirmwareBenchAdapter.__new__(FirmwareBenchAdapter)
    adapter.device = {"id": "mcu-metro", "solenoid_channel": 2, "serial_port": NODE}
    adapter.hub_transport = bench
    adapter.dut_transport = bench
    adapter.params = {}
    adapter._hub_feeds = frozenset()
    adapter._solenoid_timing = None
    adapter._db_path = db_path
    adapter._um_hub_start_state = None
    adapter._bridge_power = lambda: None  # type: ignore[method-assign]
    adapter._is_um_hub = lambda: False  # type: ignore[method-assign]
    adapter._sink = lambda _k, m: sink.append(m)  # type: ignore[method-assign]

    async def emit(kind: str, payload: dict) -> None:
        events.append((kind, payload))

    adapter._emit = emit
    return adapter, sink, events


async def test_teardown_ineffective_off_emits_event_and_flags_device(tmp_path) -> None:
    from hil_controller.db.connection import get_db, init_db

    db_path = str(tmp_path / "t.db")
    await init_db(db_path)
    async with get_db(db_path) as db:
        await db.execute(
            "INSERT INTO hosts (id, addr, capabilities_json, status) "
            "VALUES ('h', '10.0.0.3', '[]', 'available')"
        )
        await db.execute(
            "INSERT INTO devices (id, host_id, kind, capabilities_json, status, pool) "
            "VALUES ('mcu-metro', 'h', 'microcontroller', '[]', 'available', 'public')"
        )
        await db.commit()
    bench = _Bench(effective=False)
    adapter, sink, events = _teardown_adapter(bench, db_path=db_path)
    await adapter._power_off_dut()
    assert [k for k, _ in events] == ["power_control_ineffective"]
    assert events[0][1]["phase"] == "teardown" and events[0][1]["device_flagged"] is True
    assert not any("de-energised" in m for m in sink)
    async with get_db(db_path) as db:
        row = await (
            await db.execute("SELECT * FROM devices WHERE id='mcu-metro'")
        ).fetchone()
    assert row["status"] == "unavailable" and row["unavailable_kind"] == "temporary"
    assert row["unavailable_reason"].startswith("power_control_ineffective")
    assert bench.presses()[-2:] == [["port_on", "2"], ["port_on", "2"]]


async def test_teardown_ssh_error_at_precheck_is_not_a_warning() -> None:
    class _Flaky(_Bench):
        async def exec(self, argv: list[str], **kw: object) -> MagicMock:
            if argv[:2] == ["test", "-e"]:
                raise OSError("ssh: connection reset")
            return await super().exec(argv, **kw)

    bench = _Flaky(effective=False)
    adapter, sink, events = _teardown_adapter(bench)
    await adapter._power_off_dut()
    assert events == []
    assert not any("INFRA WARNING" in m for m in sink)
    assert any("cannot be verified" in m for m in sink)
    # no re-power: the last press is the OFF
    assert bench.presses()[-1] == ["port_on", "2", "--on-duration", "3.0"]


# --------------------------------------------------------------------------- #
# L3: web OFF with a probe that errors                                         #
# --------------------------------------------------------------------------- #


async def test_manual_off_with_failing_probe_is_unverified_not_500() -> None:
    from hil_controller.web.router import _manual_off

    bench = _Bench(effective=True)

    async def broken() -> bool:
        raise RuntimeError("test -e exited 255")

    note = await _manual_off(
        SolenoidHubAdapter(transport=bench), 2, cycle=False, present=broken, device_id="mcu"
    )
    assert "cannot be verified" in note


# --------------------------------------------------------------------------- #
# L6: seeder warns on an invalid solenoid_timing                               #
# --------------------------------------------------------------------------- #


def test_seeder_warns_on_invalid_solenoid_timing(caplog) -> None:
    from hil_controller.topology.seeder import solenoid_timing_json

    with caplog.at_level(logging.WARNING, logger="hil_controller.topology.seeder"):
        assert solenoid_timing_json({"id": "h", "solenoid_timing": {"hold": 4}}) is None
    rec = [r for r in caplog.records if "invalid solenoid_timing" in r.getMessage()]
    assert rec and rec[0].levelno == logging.WARNING
    assert "default" in rec[0].getMessage()


# --------------------------------------------------------------------------- #
# H1 on the esp-usbip-bridge power_cycle                                       #
# --------------------------------------------------------------------------- #


async def test_bridge_power_cycle_blipping_board_with_dead_switch_raises() -> None:
    """The bridge accepts the OFF but nothing switches; the board happens to be
    mid-reset (absent) at the first look after the window, then is back."""
    from hil_controller.adapters.esp_usbip_bridge import BridgePortPower

    states = _seq([True, False], then=True)  # pre-OFF present, one blip, back

    class _Client:
        posts: list[str] = []

        async def device_present(self, _port: str) -> bool:
            return next(states)

        async def hubs(self):  # power never reads "off": the switch is dead
            return [{"ports": [{"port": "1-1.1", "power": "on"}]}]

        async def port_power(self, port: str, on: bool, **_kw: object) -> None:
            self.posts.append(f"{port}:{'on' if on else 'off'}")

    power = BridgePortPower(_Client(), "1-1.1")  # type: ignore[arg-type]

    async def _off() -> None:
        _Client.posts.append("off")

    async def _on() -> None:
        _Client.posts.append("on")

    power.off = _off  # type: ignore[method-assign]
    power.on = _on  # type: ignore[method-assign]
    with pytest.raises(PowerOffIneffectiveError):
        await power.power_cycle(
            off_s=0,
            settle_s=0,
            disappear_timeout_s=0,
            reappear_timeout_s=0,
            require_power_drop=True,
            device="mcu-s3",
        )
    assert _Client.posts == ["off", "on"]


async def test_device_flag_reaches_the_power_api_through_the_real_loader(tmp_path) -> None:
    """PATCH require_power_drop=false, then POST /v1/devices/{id}/power: the
    loader reads the column, so a dead switch is a note, not a 502."""
    import os

    from httpx import ASGITransport, AsyncClient

    from hil_controller.db.connection import get_db
    from hil_controller.main import create_app

    db_file = str(tmp_path / "api.db")
    os.environ["HIL_DB_PATH"] = db_file
    app = create_app(db_path=db_file)
    bench = _Bench(effective=False)
    async with app.router.lifespan_context(app):
        async with get_db(db_file) as db:
            await db.execute(
                "INSERT INTO hosts (id, addr, capabilities_json, status) "
                "VALUES ('rpi-hil003', '10.0.0.3', '[]', 'available')"
            )
            await db.execute(
                "INSERT INTO devices (id, host_id, kind, serial_port, solenoid_channel, "
                "capabilities_json, status, pool) VALUES ('mcu-bp', 'rpi-hil003', "
                "'microcontroller', ?, 2, '[]', 'available', 'public')",
                (NODE,),
            )
            await db.commit()
        registry = MagicMock()
        registry.transport_for = MagicMock(return_value=bench)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer test-token-for-ci"},
        ) as c:
            app.state.host_registry = registry
            r = await c.post("/v1/devices/mcu-bp/power", json={"action": "off"})
            assert r.status_code == 502 and "power-off had no effect" in r.text
            r = await c.patch("/v1/devices/mcu-bp", json={"require_power_drop": False})
            assert r.status_code == 200
            app.state.host_registry = registry  # PATCH refreshes the registry
            r = await c.post("/v1/devices/mcu-bp/power", json={"action": "off"})
            assert r.status_code == 200, r.text
            assert "require_power_drop=false" in r.json()["verification"]
