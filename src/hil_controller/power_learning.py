"""Learned per-device power-control state: does this device's power-OFF work?

``require_power_drop`` is an operator statement ("this board is powered from
elsewhere; a missed drop is expected"). This module stores a different fact,
one the bench observes: the last time this device's power was switched OFF
with its presence checked, did it actually leave the bus?

``devices.power_control_effective``:

* NULL: unknown (never observed, or cleared with ``PATCH`` after hardware work);
* 1: the last observed OFF was a verified drop (gone, and stayed gone);
* 0: the last observed OFF left the device enumerated (``power_control_ineffective``).

plus ``power_control_checked_at`` (ISO time of that observation) and
``power_control_reason`` (where it was seen, and what was seen).

Written automatically from every path that verifies an OFF: job stages
(``power_cycle`` and friends), job teardown, the availability reconciler's
presence probe and manual power (API / web UI). The observations come from
:func:`hil_controller.adapters.power_verify.report_power_off`; a path opts in
with :func:`learn_power_control` around the power action, naming the device.
The last observation of the wrapped region is written once when it ends.

It is learned state, not configuration: the topology seeder never writes it
and the topology export never emits it (a YAML value would be a stale claim
the bench has to re-observe anyway). It reaches jobs with the rest of the row
(:func:`~hil_controller.hosts.registry.overlay_device_row`) and is shown in
``GET /v1/devices/{id}``, ``GET /v1/targets`` and the web device page.

Who reads it:

* :func:`~hil_controller.adapters.esp_native_usb.has_effective_power_control`:
  a device learned ineffective has no power switch that works, so
  ``s2_secrets_first: auto`` engages on it;
* job teardown (:mod:`hil_controller.adapters.firmware_bench`): a device that
  was already learned ineffective when the job started is not flagged
  unavailable again by an ineffective teardown OFF (log + event only), and the
  OFF itself is skipped unless the job forces it or the observation is older
  than :data:`RETEST_AFTER_S`.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from hil_controller.adapters.power_verify import observing_power_off

log = logging.getLogger(__name__)

#: The learned columns (all NULL until the first observation).
LEARNED_POWER_COLUMNS = (
    "power_control_effective",
    "power_control_checked_at",
    "power_control_reason",
)

#: A learned "ineffective" older than this is re-tested by job teardown (one
#: OFF with its presence check), so a repaired switch is learned back without a
#: ``PATCH``. Seven days.
RETEST_AFTER_S = 7 * 24 * 3600

_REASON_MAX = 400


def learned_power_control(device: dict[str, Any] | None) -> bool | None:
    """The device's learned ``power_control_effective``: True / False / None (unknown).

    Accepts the DB integer, a bool, or a string from a form ("0", "false", ...).
    """
    value = (device or {}).get("power_control_effective")
    if value is None or value == "":
        return None
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
        return None
    return bool(value)


def learned_ineffective(device: dict[str, Any] | None) -> bool:
    """True only when the device is learned to have an OFF that does nothing."""
    return learned_power_control(device) is False


def learned_age_s(device: dict[str, Any] | None, *, now: datetime | None = None) -> float | None:
    """Seconds since ``power_control_checked_at`` (None when unknown / unparsable)."""
    raw = (device or {}).get("power_control_checked_at")
    if not raw:
        return None
    try:
        at = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return ((now or datetime.now(UTC)) - at).total_seconds()


def learned_view(device: dict[str, Any] | None) -> dict[str, Any]:
    """The three learned fields as the API shows them (bool / str / str, or None)."""
    device = device or {}
    return {
        "power_control_effective": learned_power_control(device),
        "power_control_checked_at": device.get("power_control_checked_at"),
        "power_control_reason": device.get("power_control_reason"),
    }


async def record_power_control(
    db_path: str, device_id: str, effective: bool | None, reason: str = ""
) -> None:
    """Write one learned state (``None`` clears it to unknown)."""
    from hil_controller.db.connection import get_db

    at = datetime.now(UTC).isoformat() if effective is not None else None
    note = (reason or "")[:_REASON_MAX] or None
    async with get_db(db_path) as db:
        await db.execute(
            "UPDATE devices SET power_control_effective = ?, power_control_checked_at = ?, "
            "power_control_reason = ? WHERE id = ?",
            (
                None if effective is None else int(bool(effective)),
                at,
                note if effective is not None else None,
                device_id,
            ),
        )
        await db.commit()
    log.info(
        "device %s power control learned %s (%s)",
        device_id,
        {True: "effective", False: "INEFFECTIVE", None: "unknown"}[effective],
        note or "",
    )


@dataclass
class PowerOffObservations:
    """The OFF outcomes seen inside one :func:`learn_power_control` region."""

    source: str
    #: Gate for verified drops: a True observation is kept only while this
    #: returns True (job stages: only while the job's broker is up, so a board
    #: that left the bus because it rebooted by itself is not taken for a
    #: working switch). Ineffective observations are always kept.
    accept_effective: Callable[[], bool] | None = None
    #: Extra hook per observation, gated or not (job stages: when the DUT's
    #: reset took effect, for check-in freshness).
    on_observe: Callable[[bool, str], None] | None = None
    seen: list[tuple[bool, str]] = field(default_factory=list)
    ignored: int = 0

    def note(self, effective: bool, detail: str) -> None:
        if self.on_observe is not None:
            self.on_observe(effective, detail)
        if effective and self.accept_effective is not None and not self.accept_effective():
            self.ignored += 1
            return
        self.seen.append((effective, detail))

    @property
    def last(self) -> tuple[bool, str] | None:
        return self.seen[-1] if self.seen else None


@contextlib.asynccontextmanager
async def learn_power_control(
    db_path: str | None,
    device_id: str | None,
    *,
    source: str,
    accept_effective: Callable[[], bool] | None = None,
    on_observe: Callable[[bool, str], None] | None = None,
) -> AsyncGenerator[PowerOffObservations, None]:
    """Observe the OFF outcomes of the wrapped power action(s) for *device_id*.

    The last observation is written to the device's learned columns when the
    region ends (also when it raises: an ineffective OFF usually does). Only
    wrap code whose presence checks are *this* device's. Never raises from the
    write: learning must not fail a job or a manual action.
    """
    obs = PowerOffObservations(
        source=source, accept_effective=accept_effective, on_observe=on_observe
    )
    try:
        with observing_power_off(obs.note):
            yield obs
    finally:
        last = obs.last
        if last is not None and db_path and device_id:
            effective, detail = last
            what = "verified drop" if effective else "OFF had no effect"
            try:
                await record_power_control(
                    db_path, str(device_id), effective, f"{source}: {what}: {detail}"
                )
            except Exception:  # noqa: BLE001 — learning is best-effort
                log.warning("failed to record power control for %s", device_id, exc_info=True)
