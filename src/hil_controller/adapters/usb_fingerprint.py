"""UsbFingerprintAdapter — active depower+repower VID/PID capture.

Workflow:
  1. Acquire exclusive_hub lease on the device's hub_host_id.
  2. (Optionally) snapshot baseline `usbip list -l`.
  3. Solenoid port_off(channel) (this device's own channel only; never a bulk
     all_off) → wait for settle → solenoid port_on(channel).
  4. Scan for new VID/PIDs on the device's hub_port_path.
  5. (Optional reset cycle) reset the device, capture role='bootloader',
     wait for re-enum, capture role='runtime'.
  6. Release lease; upsert rows with source='learn-job'.

Every OFF is verified: the device's port must leave the scan within
``disappear_timeout_s`` and stay gone for ``absent_confirm_s`` (a port that
blips and comes back is not "off"). A port still listed means the power-off had
no effect (e.g. the solenoid no longer actuates): the channel is pressed back
ON and the learn fails with a :class:`FingerprintError` naming
``power_control_ineffective`` rather than recording IDs from a cycle that never
happened (the device's ``require_power_drop: false``, or the adapter's
``require_power_drop=False``, downgrades that to a warning).

The adapter takes a `hub` object exposing `port_on(channel)` and
`port_off(channel)` (and optionally `restore_on(channel)`), plus a `scan_fn`
returning parsed `usbip list -l`
output. In production these are wired to the SSH transport and the
SolenoidHubController in vendor/hil-detection/usb_hub.py.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timezone
from typing import Any

import aiosqlite

from hil_controller.adapters.power_verify import (
    ABSENT_CONFIRM_S,
    PowerOffIneffectiveError,
    await_absent,
    power_off_ineffective_message,
    resolve_require_power_drop,
    restore_after_ineffective,
)
from hil_controller.queue.leases import (
    LeaseConflict,
)
from hil_controller.queue.leases import (
    acquire as acquire_lease,
)
from hil_controller.queue.leases import (
    release as release_lease,
)

log = logging.getLogger(__name__)


class FingerprintError(RuntimeError):
    """Raised when prerequisites for fingerprinting aren't met."""


ScanFn = Callable[[], list[dict[str, Any]] | Awaitable[list[dict[str, Any]]]]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


async def _await_maybe(value: Any) -> Any:
    if asyncio.iscoroutine(value):
        return await value
    return value


class UsbFingerprintAdapter:
    def __init__(
        self,
        *,
        db_path: str,
        hub: Any,
        scan_fn: ScanFn,
        settle_s: float = 2.0,
        reset_settle_s: float = 1.5,
        disappear_timeout_s: float = 10.0,
        poll_s: float = 0.5,
        require_power_drop: bool = True,
        absent_confirm_s: float = ABSENT_CONFIRM_S,
    ) -> None:
        self.db_path = db_path
        self.hub = hub
        self.scan_fn = scan_fn
        self.settle_s = settle_s
        self.reset_settle_s = reset_settle_s
        self.disappear_timeout_s = disappear_timeout_s
        self.poll_s = poll_s
        self.require_power_drop = require_power_drop
        self.absent_confirm_s = absent_confirm_s

    async def _scan(self) -> list[dict[str, Any]]:
        return await _await_maybe(self.scan_fn()) or []

    async def _device_row(self, device_id: str) -> dict[str, Any]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM devices WHERE id=?",
                (device_id,),
            ) as cur:
                row = await cur.fetchone()
        if row is None:
            raise FingerprintError(f"unknown device {device_id}")
        d = dict(row)
        d["hub_host_id"] = d["hub_host_id"] or d["host_id"]
        if not d["hub_port_path"]:
            raise FingerprintError(f"device {device_id} has no hub_port_path; cannot fingerprint")
        return d

    async def _capture_for_port(self, hub_port_path: str) -> list[dict[str, Any]]:
        entries = await self._scan()
        return [e for e in entries if e.get("busid") == hub_port_path]

    async def _verify_power_dropped(
        self,
        *,
        device_id: str,
        channel: int,
        port_path: str,
        after: str,
        required: bool | None = None,
    ) -> None:
        """Fail (after pressing the channel back ON) if *port_path* does not stay gone.

        Called after an OFF; *after* names it for the message ("port_off", ...).
        """

        async def present() -> bool:
            return bool(await self._capture_for_port(port_path))

        if await await_absent(
            present,
            timeout_s=self.disappear_timeout_s,
            poll_s=self.poll_s,
            confirm_s=self.absent_confirm_s,
        ):
            return
        backend = f"solenoid ch {channel}, {after}"
        if self.require_power_drop if required is None else required:
            err = PowerOffIneffectiveError(
                device=f"{device_id} at {port_path}",
                backend=backend,
                timeout_s=self.disappear_timeout_s,
            )
            restore = getattr(self.hub, "restore_on", None) or self.hub.port_on
            try:
                # back to the known-ON state (keeping err if that fails too)
                await restore_after_ineffective(
                    lambda: _await_maybe(restore(channel)), err
                )
            except PowerOffIneffectiveError as exc:
                raise FingerprintError(str(exc)) from exc
            raise FingerprintError(str(err)) from err
        log.warning(
            "%s (require_power_drop=false: continuing)",
            power_off_ineffective_message(
                f"{device_id} at {port_path}", backend, self.disappear_timeout_s
            ),
        )

    async def _upsert(
        self,
        device_id: str,
        captured: list[dict[str, Any]],
        *,
        role: str,
        job_id: str | None,
    ) -> list[dict[str, Any]]:
        now = _now_iso()
        out: list[dict[str, Any]] = []
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            for e in captured:
                vid = (e.get("vid") or "").lower()
                pid = (e.get("pid") or "").lower()
                if not (vid and pid):
                    continue
                description = e.get("description") or None
                async with db.execute(
                    "SELECT id FROM device_usb_ids "
                    "WHERE device_id=? AND vid=? AND pid=? "
                    "AND COALESCE(iserial,'')=''",
                    (device_id, vid, pid),
                ) as cur:
                    existing = await cur.fetchone()
                if existing:
                    await db.execute(
                        "UPDATE device_usb_ids "
                        "SET role=?, description=COALESCE(description, ?), "
                        "    last_seen_at=?, learned_from_job=?, source='learn-job' "
                        "WHERE id=?",
                        (role, description, now, job_id, existing["id"]),
                    )
                    row_id = existing["id"]
                else:
                    cur = await db.execute(
                        "INSERT INTO device_usb_ids "
                        "(device_id, vid, pid, role, description, "
                        " first_seen_at, last_seen_at, learned_from_job, source) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'learn-job')",
                        (device_id, vid, pid, role, description, now, now, job_id),
                    )
                    row_id = cur.lastrowid
                async with db.execute("SELECT * FROM device_usb_ids WHERE id=?", (row_id,)) as cur:
                    row = await cur.fetchone()
                out.append(dict(row))
            await db.commit()
        return out

    async def _refuse_unsafe_channel(self, device: dict[str, Any], channel: Any) -> None:
        """Never switch a protected device or a channel that feeds a whole hub."""
        from hil_controller.adapters.solenoid_hub import host_hub_feed_channels
        from hil_controller.usb_protection import device_protected_hit, host_protected_usb_paths

        host_id = device.get("hub_host_id") or device.get("host_id")
        hit = device_protected_hit(device, await host_protected_usb_paths(self.db_path, host_id))
        if hit:
            raise FingerprintError(
                f"{device.get('id')}: on a protected USB path ({hit}); learn-usb never "
                "switches its power"
            )
        if channel is not None and int(channel) in await host_hub_feed_channels(
            self.db_path, host_id
        ):
            raise FingerprintError(
                f"{device.get('id')}: solenoid channel {channel} on {host_id} feeds a whole "
                "hub; learn-usb never switches it"
            )

    async def learn(
        self,
        *,
        device_id: str,
        job_id: str | None = None,
        include_reset_cycle: bool = False,
    ) -> list[dict[str, Any]]:
        """Drive the depower/repower sequence and upsert observations.

        Refuses (:class:`FingerprintError`) a device on one of its host's
        ``protected_usb_paths`` or on a ``hub_feed_channels`` channel before any
        lease or power action, whatever ``hub`` object the adapter was built
        with (a provider's ``SolenoidHubAdapter`` may not know the feeds).
        """
        device = await self._device_row(device_id)
        hub_host_id = device["hub_host_id"]
        port_path = device["hub_port_path"]
        channel = device["solenoid_channel"]
        await self._refuse_unsafe_channel(device, channel)
        # The device's own require_power_drop (topology), unless the adapter
        # was built with require_power_drop=False.
        required = self.require_power_drop and resolve_require_power_drop(None, device)

        # Try to claim the hub exclusively. Conflicts surface to the caller.
        try:
            lease = await acquire_lease(
                self.db_path,
                kind="exclusive_hub",
                hub_host_id=hub_host_id,
                job_id=job_id,
            )
        except LeaseConflict:
            raise

        lease_id = lease["id"]
        upserted: list[dict[str, Any]] = []
        try:
            # Only this device's own channel is switched: never a bulk all_off
            # (that is a manual web action, and it would cut other DUTs).
            if channel is not None:
                await _await_maybe(self.hub.port_off(channel))
                await asyncio.sleep(self.settle_s)
                # Baseline: the port must be empty with its channel off, else the
                # capture below would not be a fresh appearance.
                await self._verify_power_dropped(
                    device_id=device_id,
                    channel=channel,
                    port_path=port_path,
                    after="port_off",
                    required=required,
                )

            if channel is not None:
                await _await_maybe(self.hub.port_on(channel))
            await asyncio.sleep(self.settle_s)

            if include_reset_cycle:
                # First wave is treated as bootloader (board often boots into
                # bootloader on cold power-up depending on firmware).
                first = await self._capture_for_port(port_path)
                upserted.extend(
                    await self._upsert(device_id, first, role="bootloader", job_id=job_id)
                )
                # Issue a quick power cycle as a stand-in for a reset signal —
                # in real deployments a bossac double-tap would happen here.
                if channel is not None:
                    await _await_maybe(self.hub.port_off(channel))
                    await self._verify_power_dropped(
                        device_id=device_id,
                        channel=channel,
                        port_path=port_path,
                        after="reset-cycle port_off",
                        required=required,
                    )
                    await asyncio.sleep(self.reset_settle_s)
                    await _await_maybe(self.hub.port_on(channel))
                    await asyncio.sleep(self.reset_settle_s)
                second = await self._capture_for_port(port_path)
                upserted.extend(
                    await self._upsert(device_id, second, role="runtime", job_id=job_id)
                )
            else:
                observed = await self._capture_for_port(port_path)
                upserted.extend(
                    await self._upsert(device_id, observed, role="unknown", job_id=job_id)
                )
        finally:
            try:
                await release_lease(self.db_path, lease_id)
            except Exception as exc:
                log.warning("failed to release fingerprint lease: %s", exc)

        return upserted
