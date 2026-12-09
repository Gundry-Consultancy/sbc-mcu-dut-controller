"""Verify that a power-OFF actually dropped the DUT.

A power backend (solenoid-pressed hub button, esp-usbip-bridge port, Smart USB
Hub port) can report success while the DUT stays powered: a solenoid that no
longer actuates, a board back-powered from elsewhere, a hub that ignores the
request. Every power-off-then-on path checks the DUT's presence after the OFF.
A device that was enumerated before the OFF and is still enumerated after
``disappear_timeout_s`` means the power-off had **no effect**:

- the power is turned back to the known-ON state,
- the caller fails as an **infra error** (:class:`PowerOffIneffectiveError`),
  never a test verdict, and never a host wedge or a host reboot.

``require_power_drop: false`` (per stage) turns the failure back into a logged
warning, for boards known to keep power from another source.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable

#: Log / error code for an OFF that left the DUT enumerated.
POWER_CONTROL_INEFFECTIVE = "power_control_ineffective"

#: Presence callable: True while the DUT is enumerated.
PresenceFn = Callable[[], Awaitable[bool]]


async def _sleep(seconds: float) -> None:
    """Poll interval; a module-level seam stubbed by ``tests/conftest.py``."""
    await asyncio.sleep(seconds)


def power_off_ineffective_message(device: str, backend: str, timeout_s: float) -> str:
    """The one wording every path uses (job log, API note, exception)."""
    return (
        f"power-off had no effect on {device} ({backend}): device still enumerated "
        f"{timeout_s:.0f}s after the OFF; power restored to ON "
        f"({POWER_CONTROL_INEFFECTIVE}: infra error, not a test verdict)"
    )


class PowerOffIneffectiveError(RuntimeError):
    """The OFF did not drop the DUT (it stayed enumerated). Infra, not a verdict.

    Never a host wedge: the host is fine, its power switch is not.
    """

    code = POWER_CONTROL_INEFFECTIVE

    def __init__(self, *, device: str, backend: str, timeout_s: float) -> None:
        self.device = device
        self.backend = backend
        self.timeout_s = timeout_s
        super().__init__(power_off_ineffective_message(device, backend, timeout_s))


async def await_absent(present: PresenceFn, *, timeout_s: float, poll_s: float = 0.5) -> bool:
    """Poll ``present()`` until it reports False; True if the DUT left in time.

    A probe that raises counts as "still present" for that poll: an unreadable
    state is never taken as proof the power dropped.
    """
    # Counted polls, not a wall-clock deadline: a slow probe (SSH ``test -e``)
    # still gets every poll, and tests that stub ``asyncio.sleep`` terminate.
    polls = max(1, math.ceil(max(0.0, timeout_s) / poll_s)) + 1 if poll_s > 0 else 1
    for i in range(polls):
        if i:
            await _sleep(poll_s)
        try:
            if not await present():
                return True
        except Exception:  # noqa: BLE001 — unknown is not "gone"
            pass
    return False
