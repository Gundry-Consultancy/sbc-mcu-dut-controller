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
known host: if the DUT was enumerated before the OFF and still is 10 s after
it, the OFF had no effect. Power goes back ON and the action fails with
``power-off had no effect on <device> (<backend>): device still enumerated``
(``power_control_ineffective``).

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

from hil_controller.adapters.power_verify import PowerOffIneffectiveError, await_absent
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

    async def _off_verified(
        self, off: Callable[[], Awaitable[Any]], on: Callable[[], Awaitable[Any]]
    ) -> None:
        """``off()``, then fail (after ``on()``) if the DUT stayed enumerated."""
        was_present = False
        if self.present is not None:
            try:
                was_present = await self.present()
            except Exception:  # noqa: BLE001 — unknown pre-state: cannot verify
                was_present = False
        await off()
        if was_present and self.present is not None and not await await_absent(
            self.present, timeout_s=self.disappear_timeout_s
        ):
            await on()  # back to the known-ON state
            raise PowerOffIneffectiveError(
                device=self.device_id, backend=self.label, timeout_s=self.disappear_timeout_s
            )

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

    async def act(self, action: str, *, off_s: float = 2.0) -> None:
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {ACTIONS}")
        try:
            if self.kind == "solenoid":
                channel = self.channel
                assert channel is not None
                if action == "on":
                    await self.impl.port_on(channel)
                    return
                await self._off_verified(
                    lambda: self.impl.port_off(channel), lambda: self.impl.port_on(channel)
                )
                if action == "cycle":
                    await self.impl.port_on(channel)
                return
            if action == "on":
                await self.impl.on()
            elif action == "off":
                await self._off_verified(self.impl.off, self.impl.on)
            else:

                async def _off() -> None:
                    try:
                        await self.impl.off()
                    except UmHubError:
                        await self.impl.restore_on_after_failed_off()
                        raise

                await self._off_verified(_off, self.impl.on)
                try:
                    await asyncio.sleep(off_s)
                finally:
                    await self.impl.on()
        except PowerOffIneffectiveError as exc:
            raise DevicePowerError(str(exc)) from exc
        except (UmHubError, ValueError) as exc:
            raise DevicePowerError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 — bridge / solenoid errors, reported as-is
            raise DevicePowerError(f"{type(exc).__name__}: {exc}") from exc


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
    if uses_um_hub_power(device):
        hub = port_power_for_device(device, source=source, audit=db_audit(db_path))
        assert hub is not None
        return DevicePower("um-hub", hub.label, dev_id, hub, present=present)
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
        return DevicePower("bridge-port", bridge.label, dev_id, bridge, present=bridge.present)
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
