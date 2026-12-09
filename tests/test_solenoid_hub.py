"""SolenoidHubAdapter tests (M3.5).

No hardware: AsyncMock transport. The adapter shells out to a CLI on
the bench host; tests assert the exact argv shape that hits the wire.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from hil_controller.adapters import solenoid_hub as solenoid_mod
from hil_controller.adapters.power_verify import PowerOffIneffectiveError
from hil_controller.adapters.solenoid_hub import (
    DEFAULT_CLI_PATH,
    SolenoidHubAdapter,
    SolenoidHubError,
    SolenoidTiming,
    _channel_arg,
)
from hil_controller.hosts.base import ExecResult


def _result(exit_status: int = 0, stdout: str = "", stderr: str = "") -> MagicMock:
    r = MagicMock(spec=ExecResult)
    r.exit_status = exit_status
    r.stdout = stdout
    r.stderr = stderr
    return r


def _transport(default: MagicMock | None = None) -> AsyncMock:
    t = AsyncMock()
    t.exec = AsyncMock(return_value=default if default is not None else _result(0))
    return t


def _argvs(mock_transport: AsyncMock) -> list[list[str]]:
    return [c.args[0] for c in mock_transport.exec.call_args_list]


# --------------------------------------------------------------------------- #
# Helpers                                                                     #
# --------------------------------------------------------------------------- #


def test_channel_arg_accepts_valid_range() -> None:
    # Port A (0..7) = power-latch solenoids; port B (8..15) = BOOTSEL/aux
    # presses (B = A + 8), stored per-device as bootsel_channel.
    assert _channel_arg(0) == "0"
    assert _channel_arg(7) == "7"
    assert _channel_arg(8) == "8"
    assert _channel_arg(15) == "15"


def test_channel_arg_rejects_out_of_range() -> None:
    with pytest.raises(ValueError, match="out of range"):
        _channel_arg(-1)
    with pytest.raises(ValueError, match="out of range"):
        _channel_arg(16)


def test_default_cli_path_is_opt_hil() -> None:
    assert DEFAULT_CLI_PATH == "/opt/hil/solenoid_hub_cli.py"


# --------------------------------------------------------------------------- #
# Verb argv shape                                                              #
# --------------------------------------------------------------------------- #


CLI = ["python3", DEFAULT_CLI_PATH]


def _short(ch: int) -> list[str]:
    return [*CLI, "port_on", str(ch)]


def _long(ch: int, hold: float = 3.0) -> list[str]:
    return [*CLI, "port_on", str(ch), "--on-duration", str(hold)]


def _off_seq(ch: int, hold: float = 3.0) -> list[list[str]]:
    """The bank-A OFF: two normalising short ONs, then one isolated long press."""
    return [_short(ch), _short(ch), _long(ch, hold)]


def _record_sleeps(monkeypatch) -> list[float]:
    waits: list[float] = []

    async def fake_sleep(s: float) -> None:
        waits.append(s)

    monkeypatch.setattr(solenoid_mod, "_sleep", fake_sleep)
    return waits


@pytest.mark.asyncio
async def test_all_off_sends_one_long_press_per_channel_and_no_on(monkeypatch) -> None:
    waits = _record_sleeps(monkeypatch)
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    results = await hub.all_off()
    assert [r.channel for r in results] == list(range(8))
    assert {r.status for r in results} == {"no_device"}  # nothing to watch: not verified
    argvs = _argvs(tp)
    # never the CLI's blanket all_off, and no normalising ON (it would power up
    # every idle-off port at once): only the long OFF press, channel by channel
    assert all(a[2] != "all_off" and a[2] != "port_off" for a in argvs)
    assert argvs == [_long(c) for c in range(8)]
    assert waits == []


@pytest.mark.asyncio
async def test_port_on_argv() -> None:
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    await hub.port_on(3)
    assert _argvs(tp) == [["python3", DEFAULT_CLI_PATH, "port_on", "3"]]


@pytest.mark.asyncio
async def test_port_off_normalises_on_then_one_isolated_long_press(monkeypatch) -> None:
    waits = _record_sleeps(monkeypatch)
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    await hub.port_off(5)
    # 2 short ONs 3 s apart, >= 3 s wait, ONE long press (default hold 3.0 s);
    # never the CLI's port_off (it forces a short press 0.5 s before the hold)
    assert _argvs(tp) == _off_seq(5)
    assert waits == [3.0, 3.0]


@pytest.mark.asyncio
async def test_port_off_custom_hold_and_post_off(monkeypatch) -> None:
    waits = _record_sleeps(monkeypatch)
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    await hub.port_off(0, hold_s=4.5, post_off_s=2.0)
    assert _argvs(tp) == _off_seq(0, 4.5)
    assert waits == [3.0, 3.0, 2.0]  # the depower settle comes after the long press


@pytest.mark.asyncio
async def test_port_off_uses_host_timing(monkeypatch) -> None:
    waits = _record_sleeps(monkeypatch)
    tp = _transport()
    timing = {"off_hold_s": 5.0, "normalise_presses": 3, "normalise_gap_s": 4.0,
              "pre_off_wait_s": 6.0, "on_press_s": 0.25}
    hub = SolenoidHubAdapter(transport=tp, timing=timing)
    await hub.port_off(2)
    short = [*CLI, "port_on", "2", "--on-duration", "0.25"]
    assert _argvs(tp) == [short, short, short, _long(2, 5.0)]
    assert waits == [4.0, 4.0, 6.0]


@pytest.mark.asyncio
async def test_port_off_without_normalise_is_a_single_long_press(monkeypatch) -> None:
    waits = _record_sleeps(monkeypatch)
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp, timing=SolenoidTiming(normalise_presses=0))
    await hub.port_off(1)
    assert _argvs(tp) == [_long(1)]
    assert waits == []


@pytest.mark.asyncio
async def test_port_off_bank_b_keeps_legacy_cli_release(monkeypatch) -> None:
    """Bank B (BOOTSEL presses) is not a latching power button: unchanged."""
    waits = _record_sleeps(monkeypatch)
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    await hub.port_off(12)
    off = [*CLI, "port_off", "12", "--off-duration", "1.0"]
    assert _argvs(tp) == [off, off]
    assert waits == [0.12]


def test_timing_from_mapping_validates() -> None:
    assert SolenoidTiming.from_mapping(None) == SolenoidTiming()
    assert SolenoidTiming.from_json('{"off_hold_s": 4}').off_hold_s == 4.0
    with pytest.raises(ValueError, match="unknown key"):
        SolenoidTiming.from_mapping({"hold": 3})
    with pytest.raises(ValueError, match="off_hold_s"):
        SolenoidTiming.from_mapping({"off_hold_s": 0})
    with pytest.raises(ValueError, match="normalise_presses"):
        SolenoidTiming.from_mapping({"normalise_presses": -1})
    assert SolenoidTiming().off_sequence_s() == pytest.approx(0.2 * 2 + 3.0 + 3.0 + 3.0)


@pytest.mark.asyncio
async def test_samd51_uf2_argv() -> None:
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    await hub.samd51_uf2(2)
    assert _argvs(tp) == [["python3", DEFAULT_CLI_PATH, "samd51_uf2", "2"]]


@pytest.mark.asyncio
async def test_sudo_prefix_when_sudo_true() -> None:
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp, sudo=True)
    await hub.port_on(1)
    assert _argvs(tp)[0][0] == "sudo"
    assert _argvs(tp)[0][1:] == ["python3", DEFAULT_CLI_PATH, "port_on", "1"]


@pytest.mark.asyncio
async def test_custom_cli_path_and_python() -> None:
    tp = _transport()
    hub = SolenoidHubAdapter(
        transport=tp,
        cli_path="/home/pi/dev/solenoid.py",
        python="python3.11",
    )
    await hub.port_on(0)
    assert _argvs(tp) == [["python3.11", "/home/pi/dev/solenoid.py", "port_on", "0"]]


# --------------------------------------------------------------------------- #
# Error wrapping                                                              #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_port_on_raises_solenoid_hub_error_on_nonzero_exit() -> None:
    tp = _transport(_result(2, stderr="I2C: no ack on 0x20"))
    hub = SolenoidHubAdapter(transport=tp)
    with pytest.raises(SolenoidHubError, match="port_on"):
        await hub.port_on(0)


@pytest.mark.asyncio
async def test_error_message_includes_stderr_summary() -> None:
    tp = _transport(_result(2, stderr="missing adafruit_mcp230xx"))
    hub = SolenoidHubAdapter(transport=tp)
    try:
        await hub.port_on(0)
    except SolenoidHubError as exc:
        assert "missing adafruit_mcp230xx" in str(exc)
    else:
        pytest.fail("expected SolenoidHubError")


@pytest.mark.asyncio
async def test_invalid_channel_raises_before_transport_call() -> None:
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    with pytest.raises(ValueError, match="out of range"):
        await hub.port_on(99)
    assert tp.exec.await_count == 0


# --------------------------------------------------------------------------- #
# power_cycle convenience                                                     #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_power_cycle_calls_port_off_then_port_on() -> None:
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    assert await hub.power_cycle(4) is None  # no presence probe: nothing verified
    assert _argvs(tp) == [*_off_seq(4), _short(4)]


@pytest.mark.asyncio
async def test_power_cycle_passes_off_s_through_as_the_hold() -> None:
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    await hub.power_cycle(2, off_s=4.0)
    assert _argvs(tp)[2] == _long(2, 4.0)


def _presence(states: list[bool]):
    """A presence probe answering *states* in turn (the last one repeats)."""
    seen: list[bool] = []

    async def present() -> bool:
        v = states[min(len(seen), len(states) - 1)]
        seen.append(v)
        return v

    return present, seen


@pytest.mark.asyncio
async def test_power_cycle_verified_when_device_disappears() -> None:
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    present, _ = _presence([True, True, False])
    assert await hub.power_cycle(3, present=present, disappear_timeout_s=5) is True
    assert _argvs(tp) == [*_off_seq(3), _short(3)]


@pytest.mark.asyncio
async def test_power_cycle_off_without_effect_restores_on_and_raises() -> None:
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    present, seen = _presence([True])  # never leaves the bus
    with pytest.raises(PowerOffIneffectiveError) as ei:
        await hub.power_cycle(
            2, present=present, disappear_timeout_s=10, device="mcu-metro-lcd-16x2"
        )
    msg = str(ei.value)
    assert msg.startswith(
        "power-off had no effect on mcu-metro-lcd-16x2 (solenoid ch 2): device still enumerated"
    )
    assert "infra error, not a test verdict" in msg
    assert ei.value.code == "power_control_ineffective"
    # pressed back to the known-ON state (two short presses), nothing else
    assert _argvs(tp) == [*_off_seq(2), _short(2), _short(2)]
    # pre-OFF sample (present at once) + polls across the 10 s window (0.5 s)
    assert len(seen) == 1 + 21


@pytest.mark.asyncio
async def test_power_cycle_off_without_effect_tolerated_when_not_required() -> None:
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    present, _ = _presence([True])
    ok = await hub.power_cycle(2, present=present, require_power_drop=False)
    assert ok is False
    assert _argvs(tp) == [*_off_seq(2), _short(2)]


@pytest.mark.asyncio
async def test_power_cycle_absent_device_is_not_verified() -> None:
    """A DUT already off the bus cannot prove anything: no failure, no claim."""
    tp = _transport()
    hub = SolenoidHubAdapter(transport=tp)
    present, seen = _presence([False])
    assert await hub.power_cycle(2, present=present) is None
    assert seen == [False] * 7  # sampled over the 3 s pre-OFF wait, never seen
    assert _argvs(tp) == [*_off_seq(2), _short(2)]
