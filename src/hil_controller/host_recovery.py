"""Automatic recovery from a wedged host USB stack (e.g. rpi-displays ``dwc_otg``).

When ``enter_bootloader`` raises :class:`~hil_controller.adapters.bench_stages.HostUsbWedgedError`
— a DUT absent from the bus that no power-cycle brings back — the ``dwc_otg`` USB
stack on the DUT host is the likely culprit. It is **NOT runtime-rebindable**, so
only a host reboot clears it (and a wedge silently hides the host's *other* DUTs
too). This module turns that signal into action:

* :func:`mark_host_wedged` — flag every device on the host ``unavailable`` /
  ``temporary`` and set the host ``reboot_required``. ``/v1/targets`` then reports
  the devices skipped, and ``RealHostRegistry.get_adapter`` refuses to start new
  jobs on them (the gate).
* :func:`recover_wedged_hosts` — for each ``reboot_required`` host, once its
  in-flight jobs **drain**, reboot it (``all_off`` → ``sudo reboot`` → wait for it
  back → ``all_on``) and clear the devices back to ``available``. **Guarded by
  ``HIL_AUTO_HOST_REBOOT`` (default off)**: when off it only logs that a manual
  reboot is required — rebooting a shared bench host is disruptive.

The live reboot is injected (``reboot_fn`` / a transport) so the policy is
unit-testable without a bench. See ``docs/device-availability.md`` and the memory
``dwc-otg-wedge-hides-bench-reboot-fixes``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from hil_controller.db.connection import get_db, now_iso

log = logging.getLogger(__name__)

#: Real dwc_otg / USB enumeration FAILURES in `dmesg` — distinct from the benign
#: "new full-speed USB device number N using dwc_otg" enumeration lines (those
#: contain "dwc_otg" too, so a bare "dwc_otg" match false-positives). A single
#: transient "error -32" that then enumerates is normal on this bench; the probe
#: treats the by-path node as the primary presence signal and these as a storm
#: hint. Patterns seen on rpi-displays: `error -110` (FSM timeout), `error -71/-32`
#: (descriptor read), `Timed out waiting for FSM`, `device not accepting address`,
#: `unable to enumerate USB device`.
USB_DMESG_ERROR_RE = re.compile(
    r"error -(110|71|32|62)\b"
    r"|Timed out waiting for FSM"
    r"|device descriptor read/\w+, error"
    r"|device not accepting address"
    r"|unable to enumerate USB device"
    r"|cannot enumerate",
    re.IGNORECASE,
)


def presence_node(device: dict) -> str | None:
    """Resolve the filesystem path the presence probe should ``test -e``.

    ``serial_port`` wins when set (a real ``/dev/serial/by-path`` node). The
    fallback ``hub_port_path`` is a bare usb **busid** (``1-1.1.3``) — not a
    path — so it's mapped to its sysfs node (``/sys/bus/usb/devices/<busid>``),
    which exists exactly while the device is enumerated. Anything non-absolute
    gets the same mapping; probing the raw busid string would never pass.
    Returns None when the device has neither field (e.g. an SBC).
    """
    node = device.get("serial_port") or device.get("hub_port_path")
    if not node:
        return None
    node = str(node)
    if not node.startswith("/"):
        return f"/sys/bus/usb/devices/{node}"
    return node


async def _node_present(transport: Any, node: str) -> bool:
    """True if the device's by-path serial node currently exists on its host."""
    try:
        res = await asyncio.wait_for(transport.exec(["test", "-e", node]), timeout=10)
    except Exception:  # noqa: BLE001 — unreachable host / timeout = not present
        return False
    return getattr(res, "exit_status", 1) == 0


async def _node_state(transport: Any, node: str) -> tuple[bool | None, str]:
    """Three-state ``test -e`` for the presence-first pre-check.

    Returns ``(True, "")`` when *node* exists, ``(False, "")`` when ``test``
    says it does not (exit 1), and ``(None, detail)`` when the check itself
    failed (SSH error, timeout, any other exit status). The pre-check must not
    read a failed check as "absent": that would send a present board into the
    on/off power probe.
    """
    try:
        res = await asyncio.wait_for(transport.exec(["test", "-e", node]), timeout=10)
    except Exception as exc:  # noqa: BLE001 — reported, never read as absence
        return None, f"{type(exc).__name__}: {exc}".rstrip(": ")
    status = getattr(res, "exit_status", None)
    if status == 0:
        return True, ""
    if status == 1:
        return False, ""
    err = (getattr(res, "stderr", "") or "").strip()
    return None, f"test -e exit {status}" + (f": {err}" if err else "")


def usb_sysfs_node(device: dict[str, Any]) -> str | None:
    """``/sys/bus/usb/devices/<hub_port_path>`` for a device that also has a
    ``serial_port``, else None (without a ``serial_port`` the sysfs node is
    already what :func:`presence_node` checks)."""
    busid = device.get("hub_port_path")
    if not busid or not device.get("serial_port"):
        return None
    busid = str(busid)
    if busid.startswith("/"):
        return None
    return f"/sys/bus/usb/devices/{busid}"


async def _await_node_present(
    transport: Any, node: str, *, timeout_s: float, poll_s: float = 1.0
) -> bool:
    """Poll until *node* enumerates, up to ``timeout_s`` — never a single-moment
    check. A freshly-powered native-USB board (e.g. an ESP32-S3) can take several
    seconds to re-enumerate after a power-on, so gating presence on one ``test -e``
    right after a fixed settle produces false "absent" verdicts. Returns True on the
    first poll that finds the node, False if the whole window elapses without it.
    """
    attempts = max(1, int(timeout_s / poll_s))
    for i in range(attempts):
        if await _node_present(transport, node):
            return True
        if i < attempts - 1:
            await asyncio.sleep(poll_s)
    return False


async def validate_presence_active(
    transport: Any,
    *,
    channel: int,
    node: str,
    settle_s: int = 25,
    turn_on_cmd: str = "~/turn_on.sh",
    turn_off_cmd: str = "~/turn_off.sh",
) -> bool:
    """**Active** presence check for the on-demand power model: power the DUT's
    channel ON, wait for it to enumerate (polled over a window, not a single check),
    confirm dmesg is clean, then power it OFF again (idle state). Returns True iff
    present + clean.

    Needed because under on-demand power an idle device is OFF — a passive
    ``test -e`` would always say "absent". ``settle_s`` is the *upper bound* of the
    appearance window (a board can take seconds to re-enumerate), not a fixed wait.
    The channel is always turned off again in a ``finally`` so a validation never
    leaves a DUT powered.
    """
    try:
        await asyncio.wait_for(
            transport.exec(["bash", "-lc", f"{turn_on_cmd} {int(channel)}"]), timeout=10
        )
    except Exception:  # noqa: BLE001 — can't power it = can't validate = not present
        return False
    try:
        if not await _await_node_present(transport, node, timeout_s=settle_s):
            return False
        return await dmesg_usb_error_count(transport) == 0
    finally:
        try:
            await asyncio.wait_for(
                transport.exec(["bash", "-lc", f"{turn_off_cmd} {int(channel)}"]), timeout=10
            )
        except Exception:  # noqa: BLE001 — best effort; leave-on is the only failure mode
            log.warning("validate_presence_active: turn_off ch %s failed", channel)


async def _bridge_port_powered(bridge: Any, busid: str) -> bool | None:
    """Current hub power of bridge port ``busid``: True on, False off, None unknown."""
    from hil_controller.adapters.esp_usbip_bridge import EspBridgeError, find_hub_port

    try:
        found = find_hub_port(await bridge.hubs(), busid)
    except EspBridgeError as exc:
        log.debug("bridge port state for %s unavailable: %s", busid, exc)
        return None
    if found is None:
        return None
    power = found[1].get("power")
    return True if power == "on" else False if power == "off" else None


async def validate_bridge_presence(
    bridge: Any,
    device: dict,
    *,
    settle_s: float = 25.0,
    poll_s: float = 1.0,
    active: bool = True,
) -> bool:
    """Presence check for a DUT on an esp-usbip-bridge (HTTP, no shell).

    The bridge answers ``GET /api/usb/devices/{busid}`` with 200/404, replacing
    ``test -e /sys/bus/usb/devices/<busid>``; there is no dmesg to scan.

    Without ``power_control: bridge-port``, or with ``active=False``, it is a
    single passive probe and the port is never switched. With bridge power and
    ``active=True`` (the on-demand model: idle DUTs are off) the check reads the
    port's current power first:

    - on -> just poll for the device, leave it on;
    - off -> switch it on, poll up to ``settle_s``, switch it off again in a
      ``finally`` (restoring the observed off state);
    - unknown (``hubs()`` failed, port not listed, odd value) -> single passive
      probe, no power calls. A port is only ever restored to a state that was
      actually observed, so one whose prior state is unknown is never switched
      (it might have been on, and switching it off would cut a running DUT).
    """
    from hil_controller.adapters.esp_usbip_bridge import (
        BridgePortPower,
        EspBridgeError,
        bridge_power_force,
    )

    busid = device.get("hub_port_path")
    if not busid:
        return False
    force = bridge_power_force(device)
    power = BridgePortPower(bridge, str(busid), force=bool(force), poll_s=poll_s)
    if force is None or not active:
        return await power.present()
    prior = await _bridge_port_powered(bridge, str(busid))
    if prior is True:
        # Someone (a job, an operator) has it on: observe, leave it on.
        return await power.await_presence(True, timeout_s=settle_s)
    if prior is None:
        # Can't restore what we never observed: observe only, switch nothing.
        log.warning(
            "validate_bridge_presence: %s port state unknown; passive check, power not switched",
            power.label,
        )
        return await power.present()
    try:
        await power.on()
    except EspBridgeError as exc:
        log.warning("validate_bridge_presence: %s power on failed: %s", power.label, exc)
        return False
    try:
        return await power.await_presence(True, timeout_s=settle_s)
    finally:
        try:
            await power.off()
        except EspBridgeError as exc:  # best effort; leave-on is the only failure mode
            log.warning("validate_bridge_presence: %s power off failed: %s", power.label, exc)


PASSIVE_NOTE = "passive probe; power not switched"

#: Reason a probe reports when the device was already enumerated, so no power
#: was switched (the presence-first rule). Logged by the reconciler on heal.
PRESENT_BEFORE_POWER = "present before power probe"


def device_forces_power_probe(device: dict[str, Any], *, force_global: bool = False) -> bool:
    """True if the presence-first pre-check is skipped for *device*.

    ``force_global`` is ``HIL_AVAIL_FORCE_POWER_PROBE``; the per-device field is
    ``devices.force_power_probe`` (topology ``force_power_probe: true``).
    """
    return bool(force_global or device.get("force_power_probe"))


async def solenoid_channel_peers(db_path: str, device: dict[str, Any]) -> list[str]:
    """Other devices on the same solenoid channel of the same host, sorted.

    The key is ``(hub_host_id or host_id, solenoid_channel)``: the host whose
    ``turn_on.sh`` / ``turn_off.sh`` the probe runs. All devices count, whatever
    their status, because switching the channel powers every one of them.
    A channel feeding boards that have no device record (e.g. a whole hub) is
    invisible here; record those boards with the channel to get the guard.
    """
    channel = device.get("solenoid_channel")
    host_id = device.get("hub_host_id") or device.get("host_id")
    if channel is None or not host_id:
        return []
    async with get_db(db_path) as db:
        cur = await db.execute(
            "SELECT id FROM devices WHERE solenoid_channel = ? "
            "AND COALESCE(NULLIF(hub_host_id, ''), host_id) = ? AND id != ? ORDER BY id",
            (int(channel), host_id, device.get("id") or ""),
        )
        return [r["id"] for r in await cur.fetchall()]


async def probe_device_presence(
    device: dict[str, Any],
    transport_for: Callable[[str], Any] | None,
    *,
    active_power: bool = True,
    force_power_probe: bool = False,
    shared_channel_with: Sequence[str] = (),
) -> tuple[bool, str | None]:
    """The availability reconciler's presence probe: ``(present, reason)``.

    Healthy = the device's by-path node enumerates AND dmesg shows no recent USB
    error storm (bridge DUTs: the bridge reports the busid). Each "absent" answer
    carries a reason, which the reconciler stores as ``unavailable_reason``.

    ``active_power`` (``HIL_AVAIL_ACTIVE_PROBE``, default **on**) decides whether
    the probe may switch power at all. Off (opt-out): solenoid channels and
    bridge ports are never touched, so a DUT that is idle-off under on-demand
    power reads as absent and the reason says the probe was passive.

    On, the **presence-first rule** applies before any power action:

    1. Passive check first. A device that is already enumerated (someone
       powered it, a job left it on, it is always-powered) is left exactly as
       it is: no power call, result ``(True, PRESENT_BEFORE_POWER)``. On an SSH
       host a present node with a dirty dmesg is reported unhealthy, still
       without touching power. A solenoid device whose tty node is missing
       but whose USB device (``/sys/bus/usb/devices/<hub_port_path>``) is
       enumerated (UF2/BOOTSEL bootloader, crashed firmware, CDC not up) is
       powered: it is reported unhealthy and its channel is not switched.
       A pre-check that fails (SSH error, timeout, bridge unreachable) is not
       "absent": nothing is switched and the error is the reason.
    2. Only an absent device gets the active probe: a solenoid device via
       :func:`validate_presence_active` (channel on -> check -> off) and a
       bridge-port device via :func:`validate_bridge_presence` (an observed
       prior port state is restored; an unknown one is never switched). A
       solenoid that was off before the probe is put back off: a device that
       only appears when powered is on on-demand power, and its idle state is
       off.
    3. A solenoid channel that other device records share
       (``shared_channel_with``, see :func:`solenoid_channel_peers`) is never
       switched by the probe: switching it would power-cycle the other boards
       too. The device is checked passively and the reason names the peers.

    ``force_power_probe`` (``HIL_AVAIL_FORCE_POWER_PROBE``) or the device's own
    ``force_power_probe`` field skips step 1 and always runs the active probe,
    for a device whose presence check can lie (a hub that enumerates while the
    DUT behind it is dead). Only the per-device field lifts step 3: a global
    switch must not cut power to a channel that feeds other boards. Neither
    override does anything when ``active_power`` is off.
    """
    from hil_controller.adapters.esp_usbip_bridge import EspBridgeError, bridge_power_force
    from hil_controller.hosts.esp_bridge import bridge_client_of

    if transport_for is None:
        return False, None
    host_id = device.get("hub_host_id") or device.get("host_id")
    node = presence_node(device)
    channel = device.get("solenoid_channel")
    dev_id = device.get("id")
    forced = device_forces_power_probe(device, force_global=force_power_probe)
    if not host_id:
        return False, "presence probe: device has no host"
    try:
        transport = transport_for(host_id)
    except KeyError:
        return False, f"presence probe: host {host_id} is not in the registry"
    bridge = bridge_client_of(transport)
    if bridge is not None:
        # esp-usbip-bridge: HTTP presence by busid, no by-path node or dmesg.
        busid = device.get("hub_port_path")
        if not busid:
            return False, f"presence probe: no hub_port_path on bridge {host_id}"
        would_switch = active_power and bridge_power_force(device) is not None
        if would_switch and not forced:
            try:
                bridge_present = await bridge.device_present(str(busid))
            except EspBridgeError as exc:
                log.warning(
                    "presence probe: %s pre-check on bridge %s port %s failed (%s); "
                    "power not switched",
                    dev_id, host_id, busid, exc,
                )
                return False, (
                    f"presence pre-check failed on bridge {host_id} port {busid} ({exc}); "
                    "power not switched"
                )
            if bridge_present:
                log.info(
                    "presence probe: %s on bridge %s port %s %s; power not switched",
                    dev_id, host_id, busid, PRESENT_BEFORE_POWER,
                )
                return True, PRESENT_BEFORE_POWER
        if await validate_bridge_presence(bridge, device, active=active_power):
            return True, None
        reason = f"not detected on bridge {host_id} port {busid}"
        if not active_power and device.get("power_control"):
            reason += f" ({PASSIVE_NOTE})"
        return False, reason
    if node is None:
        # An SBC has no USB node — the host being reachable IS the presence
        # signal. Anything else nodeless can't be probed.
        if device.get("kind") == "sbc":
            try:
                if await transport.healthcheck():
                    return True, None
            except Exception:  # noqa: BLE001 — unreachable host
                pass
            return False, f"host {host_id} unreachable"
        return False, "presence probe: no serial_port or hub_port_path to check"
    if channel is not None and active_power:
        shared = list(shared_channel_with)
        per_device_force = bool(device.get("force_power_probe"))
        if not forced or (shared and not per_device_force):
            state, detail = await _node_state(transport, node)
            if state is None:
                log.warning(
                    "presence probe: %s pre-check on %s failed (%s); solenoid channel %s "
                    "not switched",
                    dev_id, host_id, detail, channel,
                )
                return False, (
                    f"presence pre-check failed on {host_id} ({detail}); "
                    f"solenoid channel {channel} not switched"
                )
            if state:
                # Scoped to this device's busid when known: no power was
                # switched, so no fresh kernel lines push old errors from
                # other boards out of the tail.
                busid = device.get("hub_port_path")
                errors = await dmesg_usb_error_count(
                    transport,
                    busid=str(busid) if busid and not str(busid).startswith("/") else None,
                )
                if errors:
                    return False, (
                        f"{errors} recent USB errors in {host_id} dmesg "
                        f"({node} {PRESENT_BEFORE_POWER}; solenoid channel {channel} "
                        "not switched)"
                    )
                log.info(
                    "presence probe: %s %s on %s %s; solenoid channel %s not switched",
                    dev_id, node, host_id, PRESENT_BEFORE_POWER, channel,
                )
                return True, PRESENT_BEFORE_POWER
            # No tty node. A board in its UF2/BOOTSEL bootloader, with crashed
            # firmware or with CDC not up yet is still powered and enumerated:
            # check its USB device before treating it as off.
            sysfs = usb_sysfs_node(device)
            if sysfs is not None and sysfs != node:
                usb_state, usb_detail = await _node_state(transport, sysfs)
                if usb_state is None:
                    log.warning(
                        "presence probe: %s pre-check of %s on %s failed (%s); solenoid "
                        "channel %s not switched",
                        dev_id, sysfs, host_id, usb_detail, channel,
                    )
                    return False, (
                        f"presence pre-check failed on {host_id} ({usb_detail}); "
                        f"solenoid channel {channel} not switched"
                    )
                if usb_state:
                    busid = device.get("hub_port_path")
                    log.warning(
                        "presence probe: %s USB device %s enumerated on %s but %s missing; "
                        "solenoid channel %s not switched",
                        dev_id, busid, host_id, node, channel,
                    )
                    return False, (
                        f"USB device {busid} enumerated on {host_id} but {node} missing "
                        "(bootloader, crashed firmware or no CDC; "
                        f"{PRESENT_BEFORE_POWER}; solenoid channel {channel} not switched)"
                    )
            if shared and not per_device_force:
                log.warning(
                    "presence probe: %s absent, but solenoid channel %s on %s is shared "
                    "with %s; not switching it (set force_power_probe on the device to "
                    "allow)",
                    dev_id, channel, host_id, ", ".join(shared),
                )
                return False, (
                    f"{node} not present on {host_id} (solenoid channel {channel} is "
                    f"shared with {', '.join(shared)}; power not switched, set "
                    "force_power_probe to override)"
                )
        if await validate_presence_active(transport, channel=int(channel), node=node):
            return True, None
        return False, (
            f"{node} not present on {host_id} after powering solenoid channel {channel}"
        )
    if not await _node_present(transport, node):
        if channel is not None:
            return False, (
                f"{node} not present on {host_id} "
                f"({PASSIVE_NOTE}; solenoid channel {channel} left as found)"
            )
        return False, f"{node} not present on {host_id}"
    errors = await dmesg_usb_error_count(transport)
    if errors:
        return False, f"{errors} recent USB errors in {host_id} dmesg"
    return True, None


def make_presence_probe(
    db_path: str,
    transport_for: Callable[[str], Any] | None,
    *,
    active_power: bool = True,
    force_power_probe: bool = False,
) -> Callable[[dict[str, Any]], Awaitable[tuple[bool, str | None]]]:
    """Build the reconciler's probe: :func:`probe_device_presence` plus the
    shared-solenoid-channel lookup in *db_path* (``main.py`` wires this in)."""

    async def _probe(device: dict[str, Any]) -> tuple[bool, str | None]:
        peers: list[str] = []
        if active_power and device.get("solenoid_channel") is not None:
            peers = await solenoid_channel_peers(db_path, device)
        return await probe_device_presence(
            device,
            transport_for,
            active_power=active_power,
            force_power_probe=force_power_probe,
            shared_channel_with=peers,
        )

    return _probe


def _dmesg_line_is_for(line: str, busid: str) -> bool:
    """True if a kernel line names USB device *busid* (``usb 1-1.2: ...``) or the
    hub port it sits on (``usb 1-1-port2: ...``, used for enumeration failures
    before the device gets a busid)."""
    if f"usb {busid}:" in line:
        return True
    parent, sep, port = busid.rpartition(".")
    if not sep:  # a root-hub port: 1-3 -> "usb usb1-port3:"
        bus, sep, port = busid.partition("-")
        parent = f"usb{bus}"
    return bool(sep) and port.isdigit() and f"usb {parent}-port{port}:" in line


async def dmesg_usb_error_count(
    transport: Any, *, tail: int = 60, busid: str | None = None
) -> int:
    """Count recent real USB-enumeration errors in the host's dmesg tail.

    Benign "new … device … using dwc_otg" lines are NOT counted (see
    :data:`USB_DMESG_ERROR_RE`). 0 = a clean bus; >0 = a dwc_otg/USB error storm.
    With *busid*, only lines for that device or its hub port count, so an old
    error from another board on a quiet host does not mark this one unhealthy.
    """
    try:
        res = await asyncio.wait_for(
            transport.exec(["bash", "-lc", f"dmesg | tail -n {int(tail)}"]), timeout=10
        )
    except Exception:  # noqa: BLE001 — can't read dmesg = treat as unknown/clean
        return 0
    out = getattr(res, "stdout", "") or ""
    if busid:
        out = "\n".join(ln for ln in out.splitlines() if _dmesg_line_is_for(ln, busid))
    return len(USB_DMESG_ERROR_RE.findall(out))


#: Prefix of the ``unavailable_reason`` written for a wedge — also the LIKE used
#: to clear ONLY wedge-flagged devices on recovery (never a device offlined for
#: another reason).
WEDGED_REASON_PREFIX = "host USB stack wedged"

#: Prefix written when a stage fails because the DUT host is **network-unreachable**
#: (``No route to host`` / SSH connection drop) rather than USB-wedged. Unlike a
#: wedge this is NOT SSH-rebootable (the box is already off the network); it
#: self-recovers, so we only flag the devices ``temporary`` + ``retry_after`` and
#: let the reconciler's presence probe clear them once the host is back.
UNREACHABLE_REASON_PREFIX = "host unreachable"

#: Job states that mean a worker is still using the host (not yet drained).
_ACTIVE_STATES = ("assigned", "preparing", "flashing", "running")

#: A callable that actually reboots a host by id and returns True on success.
RebootFn = Callable[[str], Awaitable[bool]]


async def mark_host_wedged(
    db_path: str, host_id: str, detail: str = "", *, reboot_eta_s: int = 300
) -> str:
    """Flag every device on *host_id* unavailable/temporary + host reboot_required.

    Matches devices by ``host_id`` OR ``hub_host_id`` (the USB-server host). Idempotent.
    Returns the reason string written.

    ``reboot_eta_s`` is the expected downtime: the flagged devices get
    ``retry_after = now + reboot_eta_s`` and the reason notes "back ~Ns", so a CI
    ``wait_for_target_available`` helper sleeps until then and re-polls instead of
    hard-failing on the transient outage. A dwc_otg reboot self-heals in ~3–5 min.
    """
    reason = f"{WEDGED_REASON_PREFIX} — {host_id} reboot required, back ~{reboot_eta_s}s"
    if detail:
        reason += f" ({detail})"
    retry_after = await _flag_host_devices(db_path, host_id, reason, reboot_eta_s)
    async with get_db(db_path) as db:
        await db.execute("UPDATE hosts SET status='reboot_required' WHERE id=?", (host_id,))
        await db.commit()
    log.warning(
        "host %s flagged wedged → reboot_required, retry_after=%s (%s)",
        host_id,
        retry_after,
        reason,
    )
    return reason


async def mark_host_unreachable(
    db_path: str, host_id: str, detail: str = "", *, reboot_eta_s: int = 300
) -> str:
    """Flag *host_id*'s devices unavailable/temporary + ``retry_after`` after a
    **network-unreachable** stage failure (``No route to host`` / SSH drop).

    Same device flagging as :func:`mark_host_wedged` (so ``/v1/targets`` advertises
    the outage and the ``get_adapter`` gate refuses new jobs), but **does not** set
    the host ``reboot_required``: an off-the-network host can't be SSH-rebooted, and
    it self-recovers. The reconciler's presence probe clears the devices once the
    host is reachable again. Idempotent; returns the reason string written.
    """
    reason = f"{UNREACHABLE_REASON_PREFIX} — {host_id} unreachable, back ~{reboot_eta_s}s"
    if detail:
        reason += f" ({detail})"
    retry_after = await _flag_host_devices(db_path, host_id, reason, reboot_eta_s)
    log.warning(
        "host %s flagged unreachable (no reboot — self-recovers), retry_after=%s (%s)",
        host_id,
        retry_after,
        reason,
    )
    return reason


async def _flag_host_devices(db_path: str, host_id: str, reason: str, reboot_eta_s: int) -> str:
    """Flag every device on *host_id* (by ``host_id`` OR ``hub_host_id``)
    ``unavailable``/``temporary`` with ``retry_after = now + reboot_eta_s``.
    Returns the ISO ``retry_after`` written. Shared by the wedge/unreachable paths.
    """
    now = now_iso()
    retry_after = (datetime.now(UTC) + timedelta(seconds=reboot_eta_s)).isoformat()
    async with get_db(db_path) as db:
        # Reset retry_attempts to 0: each NEW outage episode gets a fresh self-heal
        # budget. Without this, a device that exhausted its tries (give_up) during a
        # past outage stays unavailable forever even after the host recovers — the
        # reconciler never re-probes a give_up'd device (seen live: 8 DUTs stuck at
        # attempts=3 after the passive probe kept failing on idle-off boards).
        await db.execute(
            "UPDATE devices SET status='unavailable', unavailable_kind='temporary', "
            "unavailable_reason=?, unavailable_since=COALESCE(unavailable_since, ?), "
            "retry_after=?, retry_attempts=0, last_checked_at=? WHERE host_id=? OR hub_host_id=?",
            (reason, now, retry_after, now, host_id, host_id),
        )
        await db.commit()
    return retry_after


async def host_active_job_count(db_path: str, host_id: str) -> int:
    """How many jobs are still assigned to *host_id* in a non-terminal state."""
    placeholders = ",".join("?" * len(_ACTIVE_STATES))
    async with get_db(db_path) as db:
        cur = await db.execute(
            f"SELECT COUNT(*) AS n FROM jobs WHERE assigned_host=? AND state IN ({placeholders})",
            (host_id, *_ACTIVE_STATES),
        )
        row = await cur.fetchone()
    return int(row["n"]) if row else 0


async def list_reboot_required_hosts(db_path: str) -> list[str]:
    async with get_db(db_path) as db:
        cur = await db.execute("SELECT id FROM hosts WHERE status='reboot_required'")
        rows = await cur.fetchall()
    return [r["id"] for r in rows]


async def clear_host_recovered(db_path: str, host_id: str) -> None:
    """Clear ONLY the wedge-flagged devices on *host_id* back to available + host up."""
    now = now_iso()
    async with get_db(db_path) as db:
        await db.execute(
            "UPDATE devices SET status='available', unavailable_kind=NULL, "
            "unavailable_reason=NULL, unavailable_since=NULL, retry_attempts=0, "
            "retry_after=NULL, last_checked_at=? "
            "WHERE (host_id=? OR hub_host_id=?) AND unavailable_reason LIKE ?",
            (now, host_id, host_id, WEDGED_REASON_PREFIX + "%"),
        )
        await db.execute(
            "UPDATE hosts SET status='available', last_seen_at=? WHERE id=?", (now, host_id)
        )
        await db.commit()
    log.warning("host %s recovered — wedge-flagged devices cleared to available", host_id)


async def reboot_host(
    transport: Any,
    *,
    channel_nodes: list[tuple[int, str]] | None = None,
    all_off_cmd: str = "~/all_off.sh",
    all_on_cmd: str = "~/all_on.sh",
    turn_on_cmd: str = "~/turn_on.sh",
    turn_off_cmd: str = "~/turn_off.sh",
    wait_back_s: int = 240,
    poll_s: int = 5,
    channel_settle_s: int = 20,  # upper bound of the per-channel appearance window (polled)
) -> bool:
    """Cold-reboot a DUT host: all_off → ``sudo reboot`` → wait for it back → re-power.

    Re-powering is REQUIRED afterwards (a fresh boot leaves the solenoid ports off):

    * With ``channel_nodes`` (``[(channel, by_path_node), …]``) — the **gentle
      sequential bring-up**: turn each channel on **one at a time** with a settle,
      presence-check its node + scan dmesg for a USB error storm, then turn it
      **off again** (on-demand model: DUTs idle off; a job powers its own channel
      at start). This avoids the simultaneous-enumeration ``dwc_otg`` storm that
      ``all_on`` triggers (which can leave a board — e.g. the QT Py —
      un-enumerated). Returns the per-channel presence map so the caller can mark
      validated-present devices available and still-absent ones temporary.
    * Without it — legacy ``all_on`` (used when no channel map is available).

    Returns True iff the host came back and re-powered. ``transport`` must expose an
    async ``exec(argv)`` returning an object with ``exit_status`` (and ``stdout``).
    """

    async def _exec(argv: list[str]) -> Any:
        return await transport.exec(argv)

    log.warning("host reboot: powering all ports off")
    try:
        await _exec(["bash", "-lc", all_off_cmd])
    except Exception as exc:  # noqa: BLE001 — best effort; reboot is what matters
        log.warning("all_off before reboot failed (continuing): %s", exc)

    log.warning("host reboot: issuing sudo reboot (connection will drop)")
    try:
        await _exec(["sudo", "reboot"])
    except Exception:  # noqa: BLE001 — the box is going down; the drop is expected
        pass

    back = False
    attempts = max(1, wait_back_s // poll_s)
    for _ in range(attempts):
        await asyncio.sleep(poll_s)
        try:
            res = await _exec(["true"])
            if getattr(res, "exit_status", 1) == 0:
                back = True
                break
        except Exception:  # noqa: BLE001 — still down; keep waiting
            continue
    if not back:
        log.error("host reboot: host did not come back within %ds", wait_back_s)
        return False

    if not channel_nodes:
        log.warning("host reboot: back up; powering all ports on (legacy all_on)")
        try:
            await _exec(["bash", "-lc", all_on_cmd])
        except Exception as exc:  # noqa: BLE001
            log.error("all_on after reboot failed: %s", exc)
            return False
        return True

    log.warning(
        "host reboot: back up; sequential per-channel bring-up (%d channels)", len(channel_nodes)
    )
    for ch, node in channel_nodes:
        try:
            await _exec(["bash", "-lc", f"{turn_on_cmd} {int(ch)}"])
        except Exception as exc:  # noqa: BLE001 — keep going; report what we can
            log.warning("recovery: turn_on ch %s failed: %s", ch, exc)
            continue
        # Poll for the node over a window (a board can take seconds to enumerate),
        # not a single check after a fixed settle.
        present = (
            await _await_node_present(transport, node, timeout_s=channel_settle_s) if node else None
        )
        errs = await dmesg_usb_error_count(transport)
        log.warning("recovery ch %s: present=%s dmesg_usb_errors=%s", ch, present, errs)
        # On-demand: leave the channel OFF again; a job powers its own channel.
        try:
            await _exec(["bash", "-lc", f"{turn_off_cmd} {int(ch)}"])
        except Exception as exc:  # noqa: BLE001
            log.warning("recovery: turn_off ch %s failed: %s", ch, exc)
    return True


async def recover_wedged_hosts(
    db_path: str,
    *,
    reboot_fn: RebootFn,
    enabled: bool,
) -> list[str]:
    """For each ``reboot_required`` host: drain → (if enabled) reboot → clear.

    Returns the list of host ids actually recovered this pass. When *enabled* is
    False, logs loudly that a manual reboot is required and recovers nothing.
    """
    recovered: list[str] = []
    for host_id in await list_reboot_required_hosts(db_path):
        active = await host_active_job_count(db_path, host_id)
        if active > 0:
            log.info(
                "host %s reboot deferred — %d job(s) in flight (draining first)",
                host_id,
                active,
            )
            continue
        if not enabled:
            log.warning(
                "host %s needs a reboot to clear a wedged USB stack, but "
                "HIL_AUTO_HOST_REBOOT is off — reboot it manually, then clear it",
                host_id,
            )
            continue
        log.warning("host %s: auto-rebooting to clear wedged USB stack", host_id)
        ok = False
        try:
            ok = await reboot_fn(host_id)
        except Exception:  # noqa: BLE001
            log.exception("auto host reboot failed for %s", host_id)
        if ok:
            await clear_host_recovered(db_path, host_id)
            recovered.append(host_id)
        else:
            log.error("host %s reboot did not complete; left flagged for next pass", host_id)
    return recovered
