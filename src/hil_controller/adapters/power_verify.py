"""Verify that a power-OFF actually dropped the DUT.

A power backend (solenoid-pressed hub button, esp-usbip-bridge port, Smart USB
Hub port) can report success while the DUT stays powered: a solenoid that no
longer actuates, a board back-powered from elsewhere, a hub that ignores the
request. Every power-off-then-on path checks the DUT's presence after the OFF.

**Sustained absence.** One absent poll proves nothing: a native-USB board
(ESP32-S2/S3 CDC, RP2040, SAMD) drops off the bus for 1-3 s on every watchdog
reset, and a boot-looping board re-enumerates every few seconds. So the DUT
must be absent on consecutive polls spanning at least ``confirm_s``
(:data:`ABSENT_CONFIRM_S`, 4 s, longer than a re-enumeration); a reappearance
resets the count. Paths that switch power back ON also re-check right before
the ON: a DUT back on the bus while its port is still off means the OFF did
not hold. Limitation: a board whose own reset keeps it off the bus for longer
than the confirm window cannot be told apart from a working OFF by presence
alone.

A device that was enumerated before the OFF and is not continuously gone after
``disappear_timeout_s`` means the power-off had **no effect**:

- the power is turned back to the known-ON state,
- the caller fails as an **infra error** (:class:`PowerOffIneffectiveError`),
  never a test verdict, and never a host wedge or a host reboot.

``require_power_drop: false`` (per device in the topology, overridden per
stage) turns the failure back into a logged warning, for boards known to keep
power from another source.

**Observed outcomes.** Every verified drop (:func:`await_absent` returning
True) and every ineffective OFF (a :class:`PowerOffIneffectiveError` being
built, raised or only logged) is reported to the power-OFF observer of the
current context, if one is set (:func:`observing_power_off`). The controller
uses it to learn, per device, whether its power switch really works
(``devices.power_control_effective``, see :mod:`hil_controller.power_learning`).
With no observer set, reporting is a no-op. Only code that knows which device
the presence check belongs to sets an observer.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections.abc import Awaitable, Callable, Generator
from contextvars import ContextVar
from typing import Any

log = logging.getLogger(__name__)

#: Log / error code for an OFF that left the DUT enumerated.
POWER_CONTROL_INEFFECTIVE = "power_control_ineffective"

#: A Smart USB Hub port whose read-back proved VBUS off, yet the DUT stayed
#: enumerated: back-powered, or the port mapping is wrong. Still infra.
POWER_BACKFEED_SUSPECTED = "power_backfeed_suspected"

#: Default sustained-absence window (seconds): the DUT must stay off the bus
#: this long before an OFF counts as verified. Longer than a native-USB
#: re-enumeration (1-3 s).
ABSENT_CONFIRM_S = 4.0

#: Default window for sampling "was the DUT there before the OFF?" (seconds):
#: polled, so a board that is mid-reset at the first look is still seen.
PRESENCE_SAMPLE_S = 3.0

#: Presence callable: True while the DUT is enumerated.
PresenceFn = Callable[[], Awaitable[bool]]


#: ``observer(effective, detail)``: called synchronously with every observed
#: power-OFF outcome in the current context.
PowerOffObserver = Callable[[bool, str], None]

_POWER_OFF_OBSERVER: ContextVar[PowerOffObserver | None] = ContextVar(
    "power_off_observer", default=None
)


def report_power_off(effective: bool, detail: str = "") -> None:
    """Hand one observed OFF outcome to the current observer (no-op without one).

    ``effective=True``: the DUT left the bus and stayed gone (a verified drop).
    ``effective=False``: the OFF left it enumerated. Never raises.
    """
    observer = _POWER_OFF_OBSERVER.get()
    if observer is None:
        return
    try:
        observer(effective, detail)
    except Exception:  # noqa: BLE001 — an observer must never break a power path
        log.warning("power-off observer raised", exc_info=True)


@contextlib.contextmanager
def observing_power_off(observer: PowerOffObserver | None) -> Generator[None, None, None]:
    """Route OFF outcomes in this context (and tasks started from it) to *observer*.

    ``None`` masks an outer observer (for code that checks presence on a port
    that is not the observed device's).
    """
    token = _POWER_OFF_OBSERVER.set(observer)
    try:
        yield
    finally:
        _POWER_OFF_OBSERVER.reset(token)


async def _sleep(seconds: float) -> None:
    """Poll interval; a module-level seam stubbed by ``tests/conftest.py``."""
    await asyncio.sleep(seconds)


def power_off_ineffective_message(
    device: str,
    backend: str,
    timeout_s: float,
    *,
    detail: str | None = None,
    restore_error: str | None = None,
) -> str:
    """The one wording every path uses (job log, API note, exception)."""
    what = detail or (
        f"device still enumerated {timeout_s:.0f}s after the OFF (not continuously gone)"
    )
    restored = (
        f"power restore to ON FAILED ({restore_error}): port state unknown"
        if restore_error
        else "power restored to ON"
    )
    return (
        f"power-off had no effect on {device} ({backend}): {what}; {restored} "
        f"({POWER_CONTROL_INEFFECTIVE}: infra error, not a test verdict)"
    )


def power_backfeed_message(
    device: str, backend: str, timeout_s: float, *, restore_error: str | None = None
) -> str:
    """um-hub wording: the hub proved VBUS off, so the switch is not the problem."""
    restored = (
        f"power restore to ON FAILED ({restore_error}): port state unknown"
        if restore_error
        else "power restored to ON"
    )
    return (
        f"um-hub port reported off but {device} still enumerated {timeout_s:.0f}s later: "
        f"back-powered or wrong port mapping ({backend}); {restored} "
        f"({POWER_BACKFEED_SUSPECTED}: infra error, not a test verdict)"
    )


class PowerOffIneffectiveError(RuntimeError):
    """The OFF did not drop the DUT (it stayed enumerated). Infra, not a verdict.

    Never a host wedge: the host is fine, its power switch is not.
    """

    code = POWER_CONTROL_INEFFECTIVE

    def __init__(
        self,
        *,
        device: str,
        backend: str,
        timeout_s: float,
        detail: str | None = None,
        restore_error: str | None = None,
    ) -> None:
        self.device = device
        self.backend = backend
        self.timeout_s = timeout_s
        self.detail = detail
        self.restore_error = restore_error
        super().__init__(self._message())
        # Built only where an OFF was seen to leave the DUT enumerated (raised,
        # or logged with require_power_drop: false): an observation either way.
        report_power_off(False, self._message())

    def _message(self) -> str:
        return power_off_ineffective_message(
            self.device,
            self.backend,
            self.timeout_s,
            detail=self.detail,
            restore_error=self.restore_error,
        )

    def set_restore_error(self, exc: BaseException) -> None:
        """Record that the restore-ON itself failed (the message says so)."""
        self.restore_error = str(exc) or type(exc).__name__
        self.args = (self._message(),)


class PowerBackfeedSuspectedError(PowerOffIneffectiveError):
    """um-hub: the read-back proved VBUS off, yet the DUT stayed enumerated.

    Back-powered (e.g. through a separate log UART) or the device is mapped to
    the wrong hub port. Infra, never a verdict; subclass of
    :class:`PowerOffIneffectiveError` so every handler still catches it.
    """

    code = POWER_BACKFEED_SUSPECTED

    def _message(self) -> str:
        return power_backfeed_message(
            self.device, self.backend, self.timeout_s, restore_error=self.restore_error
        )


async def restore_after_ineffective(
    restore: Callable[[], Awaitable[Any]], err: PowerOffIneffectiveError
) -> None:
    """Switch back ON after an ineffective OFF without losing either error.

    If ``restore()`` raises, *err* is raised (its message now names the failed
    restore) chained to the restore error, so the ineffective OFF is never
    masked by a generic hub failure.
    """
    try:
        await restore()
    except Exception as exc:  # noqa: BLE001 — reported through err
        err.set_restore_error(exc)
        raise err from exc


async def probe_presence(present: PresenceFn) -> bool | None:
    """One presence reading: True/False, or None when the check itself failed."""
    try:
        return bool(await present())
    except Exception:  # noqa: BLE001 — unknown
        return None


async def await_absent(
    present: PresenceFn,
    *,
    timeout_s: float,
    poll_s: float = 0.5,
    confirm_s: float = ABSENT_CONFIRM_S,
) -> bool:
    """True once the DUT is **continuously** gone for ``confirm_s``.

    The absence must begin within ``timeout_s``; once it has, polling goes on
    (past ``timeout_s`` if need be) until ``confirm_s`` worth of consecutive
    absent polls is seen. A poll that finds the DUT present resets the count,
    and so does a probe that raises: an unreadable state is never taken as
    proof the power dropped. ``confirm_s=0`` accepts a single absent poll.

    Counted polls, not a wall-clock deadline: a slow probe (SSH ``test -e``)
    only lengthens each interval, so the absent streak always spans at least
    ``confirm_s``; and tests that stub the sleep terminate.
    """
    poll = poll_s if poll_s > 0 else 0.5
    start_polls = max(1, math.ceil(max(0.0, timeout_s) / poll) + 1)
    confirm_polls = max(0, math.ceil(max(0.0, confirm_s) / poll))
    streak = 0
    i = 0
    while True:
        if i:
            await _sleep(poll)
        absent = await probe_presence(present) is False
        streak = streak + 1 if absent else 0
        if streak > confirm_polls:
            report_power_off(True, "device left the bus after the OFF and stayed gone")
            return True
        if streak == 0 and i >= start_polls - 1:
            return False
        i += 1


async def presence_during(
    present: PresenceFn, *, window_s: float, poll_s: float = 0.5
) -> bool | None:
    """Sample "is the DUT there?" over ``window_s``; always takes the whole window.

    True as soon as one poll sees it (then just waits out the window), so a
    board that is mid-reset at the first look still counts as present. False
    when every poll that ran said absent; None when no poll could run (unknown
    pre-state: the OFF cannot be verified). Used in place of a plain wait, so
    it adds no wall time where the caller waits anyway.
    """
    poll = poll_s if poll_s > 0 else 0.5
    intervals = max(0, math.floor(max(0.0, window_s) / poll))
    seen: bool | None = None
    for i in range(intervals + 1):
        if i:
            await _sleep(poll)
        reading = await probe_presence(present)
        if reading:
            seen = True
            remaining = window_s - i * poll
            if remaining > 0:
                await _sleep(remaining)
            return True
        if reading is False:
            seen = False
    tail = window_s - intervals * poll
    if tail > 0:
        await _sleep(tail)
    return seen


async def still_absent(present: PresenceFn) -> bool:
    """One last look right before the ON: True only when the DUT reads absent.

    A failed check is not "absent": the OFF is not taken as having held.
    """
    return await probe_presence(present) is False


def resolve_require_power_drop(
    stage: dict[str, Any] | None = None, device: dict[str, Any] | None = None
) -> bool:
    """``require_power_drop``: the stage key wins, then the device field, else True.

    The device field (topology / ``devices.require_power_drop``) is NULL = unset
    = True; only an explicit false turns a missed power drop into a warning.
    """
    if stage and stage.get("require_power_drop") is not None:
        return bool(stage["require_power_drop"])
    value = (device or {}).get("require_power_drop")
    return True if value is None else bool(value)
