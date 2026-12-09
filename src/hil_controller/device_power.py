"""Manual per-device power control across every backend.

One entry point for the HTTP API (``/v1/devices/{id}/power``), the MCP tools
and the web UI buttons, so a manual switch takes the same path and the same
safety checks whatever powers the DUT:

- ``um-hub``: an Unexpected Maker Smart USB Hub port, with read-back
  (:mod:`hil_controller.adapters.um_smart_hub`);
- ``bridge-port`` / ``bridge-port:force``: an esp-usbip-bridge hub port, with
  the bridge's reported port power as read-back;
- ``solenoid``: the DUT's MCP23017 solenoid channel (no read-back: the latch
  state is not observable, only the DUT's enumeration is). The adapter is
  built through :func:`~hil_controller.adapters.solenoid_hub.solenoid_hub_for_host`
  with the host's ``hub_feed_channels``, and a device whose channel feeds a
  whole hub (rpi-hil003 ch0, the Smart USB Hub's supply) is refused outright:
  switching it would cut every board behind that hub, and the hub itself.

An ``off`` or ``cycle`` is verified when the device has a ``serial_port`` on a
known host: if the DUT was enumerated before the OFF and is not continuously
gone for 4 s (starting within 10 s), the OFF had no effect. Power goes back ON
and the action fails with ``power-off had no effect on <device> (<backend>)``
(``power_control_ineffective``; a Smart USB Hub port whose read-back proved
VBUS off: ``power_backfeed_suspected``). A device with ``require_power_drop:
false`` gets the miss as a note instead.

Only ever one device's own port. There is no bulk on/off here, and nothing
that touches a hub's controller port. Every action is written to the audit log
(``power.manual``) and the Smart USB Hub switches also as
``power.um_hub.switch``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from hil_controller.adapters.power_verify import (
    ABSENT_CONFIRM_S,
    PowerBackfeedSuspectedError,
    PowerOffIneffectiveError,
    await_absent,
    probe_presence,
    resolve_require_power_drop,
    restore_after_ineffective,
    still_absent,
)
from hil_controller.adapters.um_smart_hub import (
    UmHubError,
    UmHubPortPower,
    db_audit,
    port_power_for_device,
    rails_problem,
    uses_um_hub_power,
)

log = logging.getLogger(__name__)

ACTIONS = ("on", "off", "cycle")


class DevicePowerError(RuntimeError):
    """The power action failed (the backend's error is the message)."""


class NoPowerControlError(DevicePowerError):
    """The device has no switchable power (no solenoid channel, bridge or hub port)."""


@dataclass
class DevicePower:
    """A resolved power backend for one device."""

    kind: str  # um-hub | bridge-port | solenoid
    label: str
    device_id: str
    impl: Any
    channel: int | None = None
    #: ``test -e <serial_port>`` on the device's host, for OFF verification
    #: (None = cannot be checked). Raises when the check itself fails.
    present: Callable[[], Awaitable[bool]] | None = None
    disappear_timeout_s: float = 10.0
    absent_confirm_s: float = ABSENT_CONFIRM_S
    #: Device ``require_power_drop`` (topology / PATCH): False = a missed drop is
    #: reported in the result note, not an error (board powered from elsewhere).
    require_power_drop: bool = True

    async def _off_verified(
        self,
        off: Callable[[], Awaitable[Any]],
        on: Callable[[], Awaitable[Any]],
        notes: list[str],
    ) -> bool | None:
        """``off()`` (bridge / um-hub), then check the DUT stayed gone.

        Returns True (verified), False (not verified, not required) or None (not
        checkable). A miss with ``require_power_drop`` switches back ``on()`` and
        raises; a Smart USB Hub port (VBUS off by read-back) raises
        :class:`PowerBackfeedSuspectedError`.
        """
        was_present: bool | None = None
        if self.present is not None:
            was_present = await probe_presence(self.present)
        await off()
        if self.present is None:
            return None
        if not was_present:
            notes.append(
                "OFF not verified: presence check failed before it."
                if was_present is None
                else f"OFF not verified: {self.device_id} was not enumerated before it."
            )
            return None
        if await await_absent(
            self.present, timeout_s=self.disappear_timeout_s, confirm_s=self.absent_confirm_s
        ):
            return True
        cls = PowerBackfeedSuspectedError if self.kind == "um-hub" else PowerOffIneffectiveError
        err = cls(device=self.device_id, backend=self.label, timeout_s=self.disappear_timeout_s)
        if self.require_power_drop:
            await restore_after_ineffective(on, err)  # back to the known-ON state
            raise err
        notes.append(f"WARNING: {err.args[0]} (require_power_drop=false: not an error)")
        return False

    async def state(self) -> dict[str, Any]:
        """Read-back where the backend has one; ``readable: False`` otherwise."""
        out: dict[str, Any] = {"kind": self.kind, "label": self.label, "readable": False}
        if isinstance(self.impl, UmHubPortPower):
            hub = self.impl
            try:
                port = await hub.read()
                out.update(readable=True, powered=False, port=port)
            except UmHubError as exc:
                out["error"] = str(exc)
                return out
            try:
                info = await hub.client.hub()
                out["hub"] = {
                    k: info.get(k)
                    for k in (
                        "name", "fw", "uptime_s", "reset_reason", "s3_usb_connected", "power",
                    )
                }
            except UmHubError as exc:
                out["hub_error"] = str(exc)
                info = None
            # ``enabled`` is the switch, not power: with the hub's main or
            # upstream 5 V absent an enabled port is dead (fw docs, LED pink).
            rails = rails_problem(info) if info is not None else "hub rails unreadable"
            if port.get("enabled") and rails:
                out["note"] = f"port enabled but not powered: {rails}"
            out["powered"] = bool(port.get("enabled")) and not rails
            return out
        if self.kind == "bridge-port":
            from hil_controller.adapters.esp_usbip_bridge import EspBridgeError, find_hub_port

            try:
                found = find_hub_port(await self.impl.client.hubs(), self.impl.port)
            except EspBridgeError as exc:
                out["error"] = str(exc)
                return out
            if found is not None:
                power = found[1].get("power")
                out.update(
                    readable=power in ("on", "off"), powered=power == "on", port=found[1]
                )
            return out
        out["note"] = "solenoid latch state is not observable; check the DUT's enumeration"
        return out

    async def act(self, action: str, *, off_s: float = 2.0) -> str:
        """Switch on / off / cycle. Returns a note on the OFF verification."""
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {ACTIONS}")
        notes: list[str] = []
        verify: dict[str, Any] = {
            "present": self.present,
            "disappear_timeout_s": self.disappear_timeout_s,
            "absent_confirm_s": self.absent_confirm_s,
            "require_power_drop": self.require_power_drop,
            "device": self.device_id,
            "on_line": notes.append,
        }
        verified: bool | None = None
        try:
            if self.kind == "solenoid":
                channel = self.channel
                assert channel is not None
                if action == "on":
                    await self.impl.port_on(channel)
                    return ""
                if action == "off":
                    verified = await self.impl.port_off_verified(channel, **verify)
                else:
                    verified = await self.impl.power_cycle(channel, **verify)
            elif action == "on":
                await self.impl.on()
                return ""
            elif action == "off":
                verified = await self._off_verified(self.impl.off, self.impl.on, notes)
            else:

                async def _off() -> None:
                    try:
                        await self.impl.off()
                    except UmHubError:
                        await self.impl.restore_on_after_failed_off()
                        raise

                verified = await self._off_verified(_off, self.impl.on, notes)
                await asyncio.sleep(off_s)
                if verified and self.present is not None and not await still_absent(
                    self.present
                ):
                    cls = (
                        PowerBackfeedSuspectedError
                        if self.kind == "um-hub"
                        else PowerOffIneffectiveError
                    )
                    err = cls(
                        device=self.device_id,
                        backend=self.label,
                        timeout_s=self.disappear_timeout_s,
                        detail="device back on the bus before the ON, with its port still off",
                    )
                    if self.require_power_drop:
                        await restore_after_ineffective(self.impl.on, err)
                        raise err
                    notes.append(f"WARNING: {err.args[0]} (require_power_drop=false)")
                    verified = False
                await self.impl.on()
        except PowerOffIneffectiveError as exc:
            raise DevicePowerError(str(exc)) from exc
        except (UmHubError, ValueError) as exc:
            raise DevicePowerError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 — bridge / solenoid errors, reported as-is
            raise DevicePowerError(f"{type(exc).__name__}: {exc}") from exc
        if verified:
            notes.insert(0, f"Verified: {self.device_id} left the bus and stayed gone.")
        elif verified is None and not notes:
            notes.append("OFF not verified (no device serial node to watch).")
        return " ".join(notes)


async def resolve_device_power(
    device: dict[str, Any],
    registry: Any,
    *,
    db_path: str = "",
    source: str = "manual",
) -> DevicePower:
    """Pick the device's power backend. Raises :class:`NoPowerControlError` or ValueError.

    A solenoid backend needs ``db_path``: without it the host's hub feeds can't
    be read, so the hub-feed guard would be silently off (refused instead).
    """
    dev_id = str(device.get("id") or "")
    present = _presence_probe(device, registry)
    required = resolve_require_power_drop(None, device)
    if uses_um_hub_power(device):
        hub = port_power_for_device(device, source=source, audit=db_audit(db_path))
        assert hub is not None
        return DevicePower(
            "um-hub", hub.label, dev_id, hub, present=present, require_power_drop=required
        )
    hub_host_id = device.get("hub_host_id") or device.get("host_id")
    from hil_controller.adapters.esp_usbip_bridge import BridgePortPower, bridge_power_force

    force = bridge_power_force(device)
    if force is not None:
        from hil_controller.hosts.esp_bridge import bridge_client_of

        if registry is None:
            raise NoPowerControlError("host registry not configured")
        client = bridge_client_of(registry.transport_for(hub_host_id))
        port = device.get("hub_port_path")
        if client is None or not port:
            raise ValueError(
                f"power_control={device.get('power_control')!r} needs an esp-usbip-bridge "
                "hub host and a hub_port_path"
            )
        bridge = BridgePortPower(client, str(port), force=force)
        return DevicePower(
            "bridge-port",
            bridge.label,
            dev_id,
            bridge,
            present=bridge.present_checked,
            require_power_drop=required,
        )
    channel = device.get("solenoid_channel")
    if channel is None:
        raise NoPowerControlError(
            f"device {dev_id} has no power control (no solenoid_channel, bridge port or "
            "um-hub port)"
        )
    if registry is None:
        raise NoPowerControlError("host registry not configured")
    if not db_path:
        raise NoPowerControlError(
            "solenoid power needs the controller DB (the host's hub_feed_channels); "
            "refused rather than switching without the hub-feed guard"
        )
    from hil_controller.adapters.solenoid_hub import solenoid_hub_for_host

    adapter = await solenoid_hub_for_host(
        db_path, hub_host_id, transport=registry.transport_for(hub_host_id)
    )
    if int(channel) in adapter.hub_feed_channels:
        raise NoPowerControlError(
            f"device {dev_id}: solenoid ch {channel} feeds a whole hub on {hub_host_id} "
            "(hub_feed_channels); it is never switched by hand or by the controller"
        )
    return DevicePower(
        "solenoid",
        f"solenoid ch {channel} on {hub_host_id}",
        dev_id,
        adapter,
        int(channel),
        present=present,
        require_power_drop=required,
    )


def _presence_probe(
    device: dict[str, Any], registry: Any
) -> Callable[[], Awaitable[bool]] | None:
    """``test -e <serial_port>`` on the device's own host, or None."""
    node = device.get("serial_port")
    if not node or registry is None:
        return None
    try:
        transport = registry.transport_for(device.get("host_id"))
    except (KeyError, AttributeError):
        return None
    if transport is None or not hasattr(transport, "exec"):
        return None

    async def present() -> bool:
        res = await transport.exec(["test", "-e", str(node)])
        status = getattr(res, "exit_status", None)
        if status not in (0, 1):
            raise RuntimeError(f"test -e {node} exited {status}")
        return bool(status == 0)

    return present


async def audit_manual(
    db_path: str, power: DevicePower, action: str, *, source: str, ok: bool, error: str = ""
) -> None:
    """``power.manual`` audit row + a warning log line for every manual action."""
    log.warning(
        "manual power %s: %s (%s, device %s)%s",
        action, power.label, source, power.device_id, f" FAILED: {error}" if not ok else "",
    )
    if not db_path:
        return
    from hil_controller.db.connection import audit_event, get_db

    try:
        async with get_db(db_path) as db:
            await audit_event(
                db,
                "power.manual",
                subject=source,
                entity_id=power.device_id,
                detail={
                    "action": action, "kind": power.kind, "label": power.label,
                    "ok": ok, "error": error or None,
                },
            )
    except Exception:  # noqa: BLE001 — auditing never breaks the action
        log.warning("power.manual audit write failed", exc_info=True)
