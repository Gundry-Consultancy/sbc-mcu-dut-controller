"""Check-in freshness after a reset (review F2 of PR #57).

The freshness mark is when the reset took effect (a verified power drop, an
esptool reset line), not when the reset stage started; and only a v2 check-in
*request* counts as a check-in, not any D2B traffic.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from hil_controller.adapters import bench_stages as bs
from hil_controller.adapters.bench_stages import BenchContext, _recorded_checkin, run_stages
from hil_controller.adapters.checkin_recorder import CheckinRecorder
from hil_controller.adapters.power_verify import PowerOffIneffectiveError, report_power_off
from hil_controller.adapters.ws_checkin_identity import CheckinExpectation
from hil_controller.adapters.ws_i2c_inject import is_v2_checkin_request

USER = "mxd6c1209"
UID = "feather-esp32-v211620524"
TOPIC = f"{USER}/ws-d2b/{UID}"


def _ld(field: int, payload: bytes) -> bytes:
    return bytes([(field << 3) | 2, len(payload)]) + payload


#: ws.signal.DeviceToBroker{checkin(20): ws.checkin.D2B{request(1): Request{
#: hardware_uid(1), firmware_version(2)}}}: what a v2 board sends once per boot.
_REQUEST = _ld(1, UID.encode()) + _ld(2, b"2.0.0-alpha.1")
CHECKIN = b"\xa2\x01" + bytes([len(_ld(1, _REQUEST))]) + _ld(1, _REQUEST)
#: DeviceToBroker{i2c(34): D2B{event(2): ...}}: a running session's sensor event.
I2C_EVENT = b"\x92\x02\x04" + _ld(2, b"\x08\x01")
#: DeviceToBroker{checkin(20): D2B{complete(2): {}}}: end of an earlier handshake.
CHECKIN_COMPLETE = b"\xa2\x01\x02" + _ld(2, b"")


def test_only_a_checkin_request_is_a_checkin():
    assert is_v2_checkin_request(CHECKIN)
    assert is_v2_checkin_request(bytearray(CHECKIN))
    assert not is_v2_checkin_request(I2C_EVENT)
    assert not is_v2_checkin_request(CHECKIN_COMPLETE)
    assert not is_v2_checkin_request(b"")
    assert not is_v2_checkin_request(b"\xff\xff\xff")  # truncated varint
    assert not is_v2_checkin_request(None)


def _ctx(**kw: Any) -> BenchContext:
    ctx = BenchContext(
        dut_transport=AsyncMock(), hub_transport=AsyncMock(), flash_serial_port="/dev/x", **kw
    )
    lines: list[str] = []
    ctx.emit = lines.append
    ctx.log_lines = lines  # type: ignore[attr-defined]
    return ctx


def _accepts(ctx: BenchContext) -> tuple[str, str] | None:
    return _recorded_checkin(ctx, USER, CheckinExpectation(), "v2", True, {})


async def _run_with(ctx: BenchContext, handler, stage: dict[str, Any]) -> None:
    bs.STAGE_HANDLERS["power_cycle_test"] = handler
    real = bs.RESET_STAGE_TYPES
    bs.RESET_STAGE_TYPES = real | {"power_cycle_test"}
    try:
        await run_stages([{**stage, "type": "power_cycle_test"}], ctx)
    finally:
        bs.RESET_STAGE_TYPES = real
        del bs.STAGE_HANDLERS["power_cycle_test"]


async def test_old_session_message_inside_the_reset_stage_is_not_fresh():
    """The race: the stage starts, the OLD session's check-in lands, THEN the
    power drop is verified. Only a check-in after the drop counts."""
    rec = CheckinRecorder("h", 1884)
    ctx = _ctx(checkin_recorder=rec, protomq_port=1884)
    at: dict[str, float] = {}

    async def stage(_s, _c) -> None:
        at["old"] = time.monotonic()
        rec.record(TOPIC, at=at["old"], payload=CHECKIN)  # old session, mid-stage
        await asyncio.sleep(0.05)  # clock resolution (Windows ~16 ms)
        report_power_off(True, "gone")  # the drop is verified after it
        at["drop"] = ctx.last_reset_at

    await _run_with(ctx, stage, {})
    assert ctx.last_reset_at == at["drop"] > at["old"]
    assert _accepts(ctx) is None  # before the effective mark: stale
    rec.record(TOPIC, at=time.monotonic() + 1, payload=CHECKIN)  # the new session
    assert _accepts(ctx) == (UID, "v2")
    assert any("from the observed reset" in line for line in ctx.log_lines)


async def test_non_checkin_d2b_after_the_mark_is_not_a_checkin():
    rec = CheckinRecorder("h", 1884)
    ctx = _ctx(checkin_recorder=rec, protomq_port=1884)

    async def stage(_s, _c) -> None:
        report_power_off(True, "gone")

    await _run_with(ctx, stage, {})
    later = time.monotonic() + 1
    rec.record(TOPIC, at=later, payload=I2C_EVENT)
    rec.record(TOPIC, at=later, payload=CHECKIN_COMPLETE)
    rec.record(TOPIC, at=later)  # no payload at all
    assert _accepts(ctx) is None
    rec.record(TOPIC, at=later + 1, payload=CHECKIN)
    assert _accepts(ctx) == (UID, "v2")


async def test_unverifiable_reset_stage_uses_the_stage_end():
    rec = CheckinRecorder("h", 1884)
    ctx = _ctx(checkin_recorder=rec, protomq_port=1884)
    seen: dict[str, float] = {}

    async def stage(_s, _c) -> None:
        seen["start_mark"] = ctx.last_reset_at
        seen["mid"] = time.monotonic()
        rec.record(TOPIC, at=seen["mid"], payload=CHECKIN)  # during the stage
        await asyncio.sleep(0.05)  # clock resolution (Windows ~16 ms)

    await _run_with(ctx, stage, {})
    assert ctx.last_reset_at > seen["mid"] >= seen["start_mark"]
    assert _accepts(ctx) is None
    assert any("from the stage end" in line for line in ctx.log_lines)


async def test_a_reset_that_did_not_take_keeps_the_previous_mark():
    """A tolerated ineffective OFF (require_power_drop: false, or a softened
    trailing power_cycle): the board never reset, so the check-in it made
    before the stage still counts and reset_since_broker is restored."""
    rec = CheckinRecorder("h", 1884)
    ctx = _ctx(checkin_recorder=rec, protomq_port=1884, last_reset_at=10.0)
    rec.record(TOPIC, at=20.0, payload=CHECKIN)  # after the flash's reset

    async def stage(_s, _c) -> None:
        PowerOffIneffectiveError(device=UID, backend="solenoid ch 3", timeout_s=10)  # logged

    await _run_with(ctx, stage, {})
    assert ctx.last_reset_at == 10.0 and ctx.reset_since_broker is False
    assert _accepts(ctx) == (UID, "v2")


async def test_esptool_reset_line_marks_the_reset():
    ctx = _ctx()
    ctx.reset_before_stage = (0.0, False)
    out = "Wrote 1234 bytes\nHash of data verified.\n\nHard resetting with a watchdog...\n"
    before = time.monotonic()
    res = MagicMock(stdout=out, stderr="", exit_status=0)
    ctx.record(["esptool", "write-flash", "0x0", "fw.bin"], res)
    assert ctx.reset_marked and ctx.last_reset_at >= before
    for text in ("Staying in bootloader.\n", "Leaving...\n", "after: hard_reset\n"):
        ctx.reset_marked = False
        ctx.record(["esptool", "erase-flash"], MagicMock(stdout=text, stderr="", exit_status=0))
        assert not ctx.reset_marked, text
    ctx.record(
        ["esptool", "flash_id"],
        MagicMock(stdout="Hard resetting via RTS pin...\n", stderr="", exit_status=0),
    )
    assert ctx.reset_marked
    ctx.reset_marked = False
    ctx.record(["picotool", "load", "-v", "-x", "fw.uf2"], MagicMock(stdout="", stderr="",
                                                                    exit_status=0))
    assert ctx.reset_marked
