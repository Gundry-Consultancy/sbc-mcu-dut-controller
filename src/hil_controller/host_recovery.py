"""Automatic recovery from a wedged host USB stack (e.g. rpi-displays ``dwc_otg``).

When ``enter_bootloader`` raises :class:`~hil_controller.adapters.bench_stages.HostUsbWedgedError`
— a DUT absent from the bus that no power-cycle brings back, AND host-level
evidence (:class:`WedgeEvidence`: host-controller errors in dmesg, the DUT's
parent hub gone, or an always-on peer missing too) — the ``dwc_otg`` USB stack on
the DUT host is the likely culprit. One DUT vanishing on its own (blank flash, a
reset the job itself issued) is not a wedge and never reaches this module. The
stack is **NOT runtime-rebindable**, so only a host reboot clears it (and a
wedge silently hides the host's *other* DUTs too). This module turns that signal into action:

* :func:`mark_host_wedged` — flag every device on the host ``unavailable`` /
  ``temporary`` and set the host ``reboot_required``. ``/v1/targets`` then reports
  the devices skipped, and ``RealHostRegistry.get_adapter`` refuses to start new
  jobs on them (the gate).
* :func:`recover_wedged_hosts` — for each ``reboot_required`` host, once its
  in-flight jobs **drain**, reboot it (device channels off → ``sudo reboot`` →
  wait for it back → sequential or cascade bring-up; hub-feed channels are never
  touched, see :func:`reboot_host`) and clear the wedge-flagged devices back to
  ``available`` (a human's ``permanent`` flag is never touched). **Guarded by
  ``HIL_AUTO_HOST_REBOOT`` (default off)**: when off it only logs that a manual
  reboot is required — rebooting a shared bench host is disruptive.

The live reboot is injected (``reboot_fn`` / a transport) so the policy is
unit-testable without a bench. See ``docs/device-availability.md`` and the memory
``dwc-otg-wedge-hides-bench-reboot-fixes``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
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


#: Host-CONTROLLER failures in ``dmesg``: the USB stack itself is in trouble
#: (dwc2 / dwc_otg / xhci / ehci), not one device failing to enumerate. Unlike
#: :data:`USB_DMESG_ERROR_RE` this never matches a per-device descriptor error
#: (``error -71``), which a blank or resetting DUT triggers by itself. Only
#: these count as host-level evidence for a wedge.
HOST_CONTROLLER_ERROR_RE = re.compile(
    r"(?:dwc2|dwc_otg|xhci[_-]hcd|ehci[_-]\w+|ohci[_-]\w+)\b[^\n]*?"
    r"(?:\berror\b|died|halt|not responding|timed? ?out|fatal|abort)"
    r"|\bHC died\b"
    r"|Timed out waiting for FSM"
    r"|host controller (?:not responding|halted|died)",
    re.IGNORECASE,
)


#: Topology hint shown when a hub-feed channel would have been switched.
HUB_FEED_NOTE = "feeds a whole hub; the controller never switches it"


async def host_power_layout(db_path: str, host_id: str) -> tuple[frozenset[int], dict[str, Any]]:
    """``(hub_feed_channels, power_up)`` for *host_id* from the DB.

    ``hub_feed_channels`` (topology ``hub_feed_channels: [0]``) are solenoid
    channels that power a whole downstream hub rather than one DUT. The
    controller never switches them: not before a reboot, not in the bring-up,
    not in the presence probe, not as job power. ``power_up`` is the host's
    post-reboot bring-up config (``{}`` = legacy sequential bring-up). Unknown
    host or missing columns read as "no feeds, sequential".
    """
    try:
        async with get_db(db_path) as db:
            cur = await db.execute(
                "SELECT hub_feed_channels_json, power_up_json FROM hosts WHERE id=?", (host_id,)
            )
            row = await cur.fetchone()
    except Exception:  # noqa: BLE001 — an old DB without the columns
        return frozenset(), {}
    if row is None:
        return frozenset(), {}
    feeds = frozenset(int(c) for c in json.loads(row["hub_feed_channels_json"] or "[]"))
    power_up = json.loads(row["power_up_json"]) if row["power_up_json"] else {}
    return feeds, power_up if isinstance(power_up, dict) else {}


_DMESG_TS_RE = re.compile(r"^\[\s*(\d+(?:\.\d+)?)\]")
_UPTIME_RE = re.compile(r"^uptime=(\d+(?:\.\d+)?)", re.MULTILINE)


async def dmesg_host_controller_errors(
    transport: Any, *, tail: int = 200, window_s: float = 600.0
) -> list[str]:
    """Host-controller error lines (:data:`HOST_CONTROLLER_ERROR_RE`) from the
    last ``window_s`` seconds of the kernel log.

    A quiet host's dmesg tail can hold errors from hours ago; those say nothing
    about the DUT that just vanished. Line timestamps (``[ 1234.567]``, seconds
    since boot) are compared with ``/proc/uptime``. Lines without a timestamp,
    or a host whose uptime can't be read, are not filtered.
    """
    cmd = f"echo uptime=$(cut -d' ' -f1 /proc/uptime); dmesg | tail -n {int(tail)}"
    try:
        res = await asyncio.wait_for(transport.exec(["bash", "-lc", cmd]), timeout=10)
    except Exception:  # noqa: BLE001 — can't read dmesg = no evidence either way
        return []
    out = getattr(res, "stdout", "") or ""
    m = _UPTIME_RE.search(out)
    uptime = float(m.group(1)) if m else None
    hits = []
    for ln in out.splitlines():
        if not HOST_CONTROLLER_ERROR_RE.search(ln):
            continue
        ts = _DMESG_TS_RE.match(ln.strip())
        if uptime is not None and ts and uptime - float(ts.group(1)) > window_s:
            continue  # an old error: not evidence about this failure
        hits.append(ln.strip())
    return hits


def parent_hub_busid(busid: str | None) -> str | None:
    """The busid of the hub a device hangs off: ``1-1.1.3`` -> ``1-1.1``,
    ``1-3`` -> ``usb1`` (the root hub). None for no/odd busid."""
    if not busid or str(busid).startswith("/"):
        return None
    busid = str(busid)
    parent, sep, _port = busid.rpartition(".")
    if sep:
        return parent
    bus, sep, _port = busid.partition("-")
    return f"usb{bus}" if sep and bus.isdigit() else None


#: An always-on peer for wedge evidence: its serial node and the busid of the
#: hub it hangs off (``None`` = unknown). A bare string is a node with no
#: known parent.
PeerSpec = tuple[str, str | None] | str


def _peer(spec: PeerSpec) -> tuple[str, str | None]:
    if isinstance(spec, str):
        return spec, None
    node, parent = spec
    return str(node), (str(parent) if parent else None)


@dataclass
class WedgeEvidence:
    """What the host looks like when one DUT has vanished from USB.

    A DUT that disappears on its own (blank flash, a reset the job just issued,
    a dead board) is NOT a host wedge. A wedged host USB stack takes more than
    one device with it, so the host is only flagged for a reboot when there is
    host-level evidence: host-controller errors in dmesg, the DUT's parent hub
    gone, or an always-on peer missing TOGETHER WITH its own parent hub.

    A peer that is gone while its parent hub is still enumerated is a hub whose
    downstream ports went dark (rpi-hil003: the Maker hub's controller reset and
    booted with its six DUT ports off, while hub 1-1.1.1 stayed on the bus). A
    Pi reboot does not bring those ports back, so it is reported
    (``peers_ports_off``) but is never wedge evidence. A peer whose parent hub
    is unknown never counts either.
    """

    host_errors: list[str] = field(default_factory=list)
    parent_hub: str | None = None
    parent_present: bool | None = None
    peers_checked: list[str] = field(default_factory=list)
    #: Peers gone together with their parent hub: wedge evidence.
    peers_missing: list[str] = field(default_factory=list)
    #: Peers gone while their parent hub is present (or unknown): hub ports off,
    #: not a host wedge.
    peers_ports_off: list[str] = field(default_factory=list)

    @property
    def wedged(self) -> bool:
        return bool(self.host_errors) or self.parent_present is False or bool(self.peers_missing)

    def describe(self) -> str:
        parts = []
        if self.host_errors:
            parts.append(f"{len(self.host_errors)} host-controller error(s) in dmesg "
                         f"(last: {self.host_errors[-1][:120]})")
        else:
            parts.append("no host-controller errors in dmesg")
        if self.parent_hub:
            state = {True: "present", False: "MISSING", None: "unknown"}[self.parent_present]
            parts.append(f"parent hub {self.parent_hub} {state}")
        if self.peers_checked:
            parts.append(
                f"{len(self.peers_missing)}/{len(self.peers_checked)} always-on peer(s) missing"
                + (f" ({', '.join(self.peers_missing)})" if self.peers_missing else "")
            )
        if self.peers_ports_off:
            parts.append(
                f"{len(self.peers_ports_off)} always-on peer(s) gone under a present hub: "
                f"downstream hub ports off, not a host wedge ({', '.join(self.peers_ports_off)})"
            )
        return "; ".join(parts)


async def gather_wedge_evidence(
    transport: Any,
    *,
    busid: str | None,
    peer_nodes: Sequence[PeerSpec] = (),
    peer_checks: int = 3,
    peer_recheck_s: float = 5.0,
) -> WedgeEvidence:
    """Collect :class:`WedgeEvidence` for a DUT at *busid* on the host behind
    *transport*. ``peer_nodes`` are OTHER devices on the same host that should
    be enumerated right now (no on-demand channel of their own, e.g. boards
    behind an always-on hub), as ``(serial_node, parent_hub_busid)`` pairs
    (see :func:`always_on_peers`). Idle on-demand DUTs are off by design, so
    they must not be passed: their absence says nothing about the host.

    A peer only counts as missing when it is absent on every one of
    ``peer_checks`` looks, ``peer_recheck_s`` apart (default 3 over ~10 s), AND
    its parent hub is absent from sysfs too. A running board can leave USB for a
    few seconds on its own (WipperSnapper reboots every 40-90 s while its broker
    is gone), and a smart hub can switch its own ports off; neither must get a
    healthy host flagged.
    """
    ev = WedgeEvidence(host_errors=await dmesg_host_controller_errors(transport))
    ev.parent_hub = parent_hub_busid(busid)
    if ev.parent_hub:
        state, _detail = await _node_state(transport, f"/sys/bus/usb/devices/{ev.parent_hub}")
        ev.parent_present = state
    peers = [_peer(p) for p in peer_nodes]
    parents = dict(peers)
    missing: list[str] = []
    for node, _parent in peers:
        ev.peers_checked.append(node)
        state, _detail = await _node_state(transport, node)
        if state is False:
            missing.append(node)
    for _ in range(max(1, peer_checks) - 1):
        if not missing:
            break
        await asyncio.sleep(peer_recheck_s)
        still: list[str] = []
        for node in missing:
            state, _detail = await _node_state(transport, node)
            if state is False:
                still.append(node)
        missing = still
    hub_state: dict[str, bool | None] = {}
    for node in missing:
        parent = parents.get(node)
        if parent and parent not in hub_state:
            hub_state[parent], _detail = await _node_state(
                transport, f"/sys/bus/usb/devices/{parent}"
            )
        if parent and hub_state[parent] is False:
            ev.peers_missing.append(node)
        else:
            ev.peers_ports_off.append(node)
    return ev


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


#: Upper bound for one ``turn_off.sh`` run: 2 normalising ON presses 3 s apart,
#: a 3 s wait, a 3 s long press and a 3 s depower wait (~12.4 s) plus three CLI
#: start-ups (venv + Blinka import, ~1-2 s each on a Pi). A host with longer
#: ``solenoid_timing`` gets its own sequence length added.
TURN_OFF_TIMEOUT_S = 45.0

#: Window for a powered-off device to leave the bus after ``turn_off.sh``.
OFF_DISAPPEAR_TIMEOUT_S = 10.0

#: Gap between the two ``turn_on.sh`` presses that restore a port after an OFF
#: that did not take.
RESTORE_GAP_S = 3.0

#: turn_off.sh environment variables for :class:`SolenoidTiming` fields.
_TURN_OFF_ENV = {
    "on_press_s": "HIL_SOLENOID_ON_PRESS_S",
    "normalise_presses": "HIL_SOLENOID_NORMALISE_PRESSES",
    "normalise_gap_s": "HIL_SOLENOID_NORMALISE_GAP_S",
    "pre_off_wait_s": "HIL_SOLENOID_PRE_OFF_WAIT_S",
}


def turn_off_command(turn_off_cmd: str, channel: int, timing: Any = None) -> str:
    """The ``turn_off.sh`` command line for *channel* with the host's timings.

    Default timings give the plain ``<cmd> <ch>`` (turn_off.sh's own defaults
    match :class:`~hil_controller.adapters.solenoid_hub.SolenoidTiming`).
    Otherwise non-default fields go in as ``HIL_SOLENOID_*`` env assignments
    and the hold as the second argument.
    """
    from hil_controller.adapters.solenoid_hub import SolenoidTiming

    base = f"{turn_off_cmd} {int(channel)}"
    if timing is None or timing == SolenoidTiming():
        return base
    default = SolenoidTiming()
    env = [
        f"{var}={getattr(timing, name)}"
        for name, var in _TURN_OFF_ENV.items()
        if getattr(timing, name) != getattr(default, name)
    ]
    return " ".join([*env, base, str(timing.off_hold_s)])


def _turn_off_timeout(timing: Any = None) -> float:
    extra = 0.0
    if timing is not None:
        from hil_controller.adapters.solenoid_hub import SolenoidTiming

        extra = max(0.0, 2 * timing.off_sequence_s() - 2 * SolenoidTiming().off_sequence_s())
    return TURN_OFF_TIMEOUT_S + extra


async def _verify_node_gone(transport: Any, node: str, *, timeout_s: float) -> bool:
    """After an OFF: True once *node* is gone and stays gone (sustained absence,
    see :func:`~hil_controller.adapters.power_verify.await_absent`). A failed
    check counts as present."""
    from hil_controller.adapters.power_verify import await_absent

    async def present() -> bool:
        state, _detail = await _node_state(transport, node)
        return state is not False

    return await await_absent(present, timeout_s=timeout_s, poll_s=1.0)


async def turn_off_verified(
    transport: Any,
    *,
    channel: int,
    node: str,
    turn_on_cmd: str = "~/turn_on.sh",
    turn_off_cmd: str = "~/turn_off.sh",
    timing: Any = None,
    disappear_timeout_s: float = OFF_DISAPPEAR_TIMEOUT_S,
    device: str | None = None,
) -> str | None:
    """Run ``turn_off.sh`` on a channel whose *node* is enumerated and verify it.

    Returns None when the node left the bus. When it is still there after
    ``disappear_timeout_s`` the OFF had no effect: the channel is pressed back
    ON (the known state) and the ``power_control_ineffective`` message is
    returned (and logged). Never a host wedge. Raises if turn_off.sh itself
    fails or times out.
    """
    from hil_controller.adapters.power_verify import (
        PowerOffIneffectiveError,
        restore_after_ineffective,
    )

    await asyncio.wait_for(
        transport.exec(["bash", "-lc", turn_off_command(turn_off_cmd, channel, timing)]),
        timeout=_turn_off_timeout(timing),
    )
    if await _verify_node_gone(transport, node, timeout_s=disappear_timeout_s):
        return None
    err = PowerOffIneffectiveError(
        device=device or node, backend=f"solenoid ch {int(channel)}", timeout_s=disappear_timeout_s
    )

    async def _restore() -> None:
        # Back to the known-ON state: two short presses (turn_on.sh is one).
        for i in range(2):
            if i:
                await asyncio.sleep(RESTORE_GAP_S)
            await asyncio.wait_for(
                transport.exec(["bash", "-lc", f"{turn_on_cmd} {int(channel)}"]), timeout=10
            )

    try:
        await restore_after_ineffective(_restore, err)
    except PowerOffIneffectiveError:
        pass  # err's message now names the failed restore too
    log.error("%s", err)
    return str(err)


async def validate_presence_active(
    transport: Any,
    *,
    channel: int,
    node: str,
    settle_s: int = 25,
    turn_on_cmd: str = "~/turn_on.sh",
    turn_off_cmd: str = "~/turn_off.sh",
    timing: Any = None,
    notes: list[str] | None = None,
    verify_off: bool = True,
) -> bool:
    """**Active** presence check for the on-demand power model: power the DUT's
    channel ON, wait for it to enumerate (polled over a window, not a single check),
    confirm dmesg is clean, then power it OFF again (idle state). Returns True iff
    present + clean.

    Needed because under on-demand power an idle device is OFF — a passive
    ``test -e`` would always say "absent". ``settle_s`` is the *upper bound* of the
    appearance window (a board can take seconds to re-enumerate), not a fixed wait.
    The channel is always turned off again in a ``finally`` so a validation never
    leaves a DUT powered. ``timing`` is the host's solenoid timing.

    The OFF is verified for a device that enumerated: if its node is still there
    after the OFF, the OFF had no effect (``power_control_ineffective``). The
    channel is pressed back ON (the known state), the message is appended to
    *notes*, and the presence answer stands: the device is there, its power
    switch is what does not work. ``verify_off=False`` (the device's
    ``require_power_drop: false``) sends the OFF without checking it.
    """
    try:
        await asyncio.wait_for(
            transport.exec(["bash", "-lc", f"{turn_on_cmd} {int(channel)}"]), timeout=10
        )
    except Exception:  # noqa: BLE001 — can't power it = can't validate = not present
        return False
    appeared = False
    try:
        if not await _await_node_present(transport, node, timeout_s=settle_s):
            return False
        appeared = True
        return await dmesg_usb_error_count(transport) == 0
    finally:
        try:
            if appeared and verify_off:
                msg = await turn_off_verified(
                    transport,
                    channel=int(channel),
                    node=node,
                    turn_on_cmd=turn_on_cmd,
                    turn_off_cmd=turn_off_cmd,
                    timing=timing,
                )
                if msg and notes is not None:
                    notes.append(msg)
            else:
                await asyncio.wait_for(
                    transport.exec(
                        ["bash", "-lc", turn_off_command(turn_off_cmd, int(channel), timing)]
                    ),
                    timeout=_turn_off_timeout(timing),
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


async def validate_um_hub_presence(
    transport: Any,
    device: dict[str, Any],
    node: str,
    *,
    active: bool = True,
    forced: bool = False,
    settle_s: float = 25.0,
    poll_s: float = 1.0,
    audit: Any = None,
) -> tuple[bool, str | None]:
    """Presence probe for a ``power_control: um-hub`` DUT (Smart USB Hub port).

    The DUT's USB is on an SSH host (``test -e <by-path node>``); the hub only
    switches and reads back its port. The hub's read-back (``enabled``,
    ``occupied``, ``fault``, volts/mA) is used as evidence and quoted in the
    reason, and it makes the restore exact:

    1. Presence first (skipped when ``forced``): node present -> healthy unless
       the dmesg tail shows errors for its busid; nothing is switched. A failed
       check (SSH error) is reported, not read as absence; nothing is switched.
    2. Absent: read the port once (``GET /api/ports/{n}``).
       - unreadable -> nothing switched (an unknown state can't be restored);
       - over-current ``fault`` -> reported, nothing switched;
       - ``active`` off (``HIL_AVAIL_ACTIVE_PROBE=0``) -> passive, reported;
       - port **on** -> the device is absent with power on: reported, left on;
       - port off and nothing plugged in (``occupied`` false) -> reported,
         nothing switched (the sense line works with power off);
       - port **off**, occupied -> switch on, poll up to ``settle_s``, switch
         it **off again** in a ``finally`` (restoring the observed state).
    """
    from hil_controller.adapters.um_smart_hub import (
        UmHubError,
        describe_port,
        port_power_for_device,
    )

    host_id = device.get("hub_host_id") or device.get("host_id")
    try:
        hub = port_power_for_device(device, source="availability-probe", audit=audit)
    except ValueError as exc:
        return False, f"um-hub power config invalid ({exc}); power not switched"
    assert hub is not None
    if not forced:
        state, detail = await _node_state(transport, node)
        if state is None:
            return False, (
                f"presence pre-check failed on {host_id} ({detail}); {hub.label} not switched"
            )
        if state:
            busid = device.get("hub_port_path")
            errors = await dmesg_usb_error_count(
                transport,
                busid=str(busid) if busid and not str(busid).startswith("/") else None,
            )
            if errors:
                return False, (
                    f"{errors} recent USB errors in {host_id} dmesg ({node} "
                    f"{PRESENT_BEFORE_POWER}; {hub.label} not switched)"
                )
            log.info(
                "presence probe: %s %s on %s %s; %s not switched",
                device.get("id"), node, host_id, PRESENT_BEFORE_POWER, hub.label,
            )
            return True, PRESENT_BEFORE_POWER
    try:
        entry = await hub.read()
    except UmHubError as exc:
        log.warning("presence probe: %s state unreadable: %s", hub.label, exc)
        return False, (
            f"{node} not present on {host_id}; {hub.label} state unreadable ({exc}); "
            "power not switched"
        )
    desc = describe_port(entry)
    if entry.get("fault"):
        return False, (
            f"{node} not present on {host_id}; {hub.label} reports an over-current fault "
            f"({desc}); power not switched"
        )
    if not active:
        return False, f"{node} not present on {host_id} ({hub.label}: {desc}; {PASSIVE_NOTE})"
    if entry.get("enabled"):
        if await _await_node(transport, node, settle_s=min(settle_s, 5.0), poll_s=poll_s):
            return True, None
        return False, (
            f"{node} not present on {host_id} with {hub.label} powered ({desc}); "
            "power left on"
        )
    if not entry.get("occupied"):
        return False, (
            f"{node} not present on {host_id}; nothing plugged into {hub.label} ({desc}); "
            "power not switched"
        )
    try:
        await hub.on()
    except UmHubError as exc:
        return False, f"{node} not present on {host_id}; {hub.label} power on failed: {exc}"
    try:
        if await _await_node(transport, node, settle_s=settle_s, poll_s=poll_s):
            return True, None
        return False, (
            f"{node} not present on {host_id} after powering {hub.label} for {settle_s:.0f}s"
        )
    finally:
        try:
            await hub.off()  # restore the observed (off) state
        except UmHubError as exc:  # best effort; leave-on is the only failure mode
            log.warning("presence probe: %s restore off failed: %s", hub.label, exc)


async def _await_node(transport: Any, node: str, *, settle_s: float, poll_s: float) -> bool:
    deadline = asyncio.get_running_loop().time() + settle_s
    while True:
        if await _node_present(transport, node):
            return True
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(poll_s)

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
    hub_feed: bool = False,
    power_audit: Any = None,
    solenoid_timing: Any = None,
) -> tuple[bool, str | None]:
    """The availability reconciler's presence probe: ``(present, reason)``.

    ``solenoid_timing``: the host's :class:`SolenoidTiming` for the active
    probe's OFF. A present device whose OFF had no effect is still present; the
    reason then carries the ``power_control_ineffective`` message.

    ``hub_feed``: the device's solenoid channel is one of its host's
    ``hub_feed_channels`` (it powers a whole hub). Such a channel is never
    switched, whatever the overrides: the device is only checked passively.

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
       A ``power_control: um-hub`` device (Smart USB Hub port) goes to
       :func:`validate_um_hub_presence`: the hub's read-back decides, an
       observed-off port is restored to off, an unreadable one never switched.
    3. A solenoid channel that other device records share
       (``shared_channel_with``, see :func:`solenoid_channel_peers`) is never
       switched by the probe: switching it would power-cycle the other boards
       too. The device is checked passively and the reason names the peers.

    ``force_power_probe`` (``HIL_AVAIL_FORCE_POWER_PROBE``) or the device's own
    ``force_power_probe`` field skips step 1 and always runs the active probe,
    for a device whose presence check can lie (a hub that enumerates while the
    DUT behind it is dead). Step 3 is lifted only by the device's own
    ``allow_shared_channel_probe`` field (A-20: the two used to be one flag); a
    global switch never cuts power to a channel that feeds other boards. Each
    field works alone; set both for "always power-probe this device, shared
    channel or not". Neither does anything when ``active_power`` is off.
    """
    from hil_controller.adapters.esp_usbip_bridge import EspBridgeError, bridge_power_force
    from hil_controller.adapters.um_smart_hub import uses_um_hub_power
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
    if node is not None and uses_um_hub_power(device):
        # Smart USB Hub port: presence first, then the hub's read-back decides
        # (an observed-off port is restored to off; unknown is never switched).
        return await validate_um_hub_presence(
            transport, device, node, active=active_power, forced=forced, audit=power_audit
        )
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
    if channel is not None and active_power and hub_feed:
        state, detail = await _node_state(transport, node)
        if state:
            return True, PRESENT_BEFORE_POWER
        if state is None:
            return False, f"presence pre-check failed on {host_id} ({detail}); power not switched"
        return False, (
            f"{node} not present on {host_id} (solenoid channel {channel} {HUB_FEED_NOTE}; "
            "power not switched)"
        )
    if channel is not None and active_power:
        shared = list(shared_channel_with)
        guard_shared = bool(shared) and not device.get("allow_shared_channel_probe")
        if not forced or guard_shared:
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
            if guard_shared:
                log.warning(
                    "presence probe: %s absent, but solenoid channel %s on %s is shared "
                    "with %s; not switching it (set allow_shared_channel_probe on the "
                    "device to allow)",
                    dev_id, channel, host_id, ", ".join(shared),
                )
                return False, (
                    f"{node} not present on {host_id} (solenoid channel {channel} is "
                    f"shared with {', '.join(shared)}; power not switched, set "
                    "allow_shared_channel_probe to override)"
                )
        notes: list[str] = []
        from hil_controller.adapters.power_verify import resolve_require_power_drop

        if await validate_presence_active(
            transport,
            channel=int(channel),
            node=node,
            timing=solenoid_timing,
            notes=notes,
            verify_off=resolve_require_power_drop(None, device),
        ):
            return True, ("; ".join(notes) or None)
        if notes:
            return False, "; ".join(notes)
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
    shared-solenoid-channel lookup in *db_path* (``main.py`` wires this in).
    Smart USB Hub switches the probe makes are audited in *db_path*."""
    from hil_controller.adapters.um_smart_hub import db_audit

    async def _probe(device: dict[str, Any]) -> tuple[bool, str | None]:
        peers: list[str] = []
        feed = False
        timing = None
        channel = device.get("solenoid_channel")
        if active_power and channel is not None:
            peers = await solenoid_channel_peers(db_path, device)
            host_id = device.get("hub_host_id") or device.get("host_id")
            if host_id:
                from hil_controller.adapters.solenoid_hub import host_solenoid_timing

                feeds, _power_up = await host_power_layout(db_path, str(host_id))
                feed = int(channel) in feeds
                timing = await host_solenoid_timing(db_path, str(host_id))
        from hil_controller.power_learning import learn_power_control

        # The active probe's OFF is checked against this device's own node:
        # its outcome is learned into power_control_effective.
        async with learn_power_control(
            db_path, str(device.get("id") or "") or None, source="presence probe"
        ):
            return await probe_device_presence(
                device,
                transport_for,
                active_power=active_power,
                force_power_probe=force_power_probe,
                shared_channel_with=peers,
                hub_feed=feed,
                power_audit=db_audit(db_path),
                solenoid_timing=timing,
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


#: A kernel line about one USB device, interface or hub port: ``usb 1-1.2:``,
#: ``usb 1-1-port2:``, ``usb usb1-port3:``, ``hub 1-1:1.0:``,
#: ``cdc_acm 1-1.3:1.0:``. Lines without one (``dwc_otg ... Timed out waiting
#: for FSM``, ``xhci_hcd 0000:01:00.0: HC died``) are host-wide.
_USB_DEVICE_PREFIX_RE = re.compile(
    r"(?<![\w.])(?:usb\d+-port\d+|\d+-\d+(?:\.\d+)*(?:-port\d+)?(?::\d+\.\d+)?):"
)


def _dmesg_line_counts_for(line: str, busid: str) -> bool:
    """Busid-scoped filter for :func:`dmesg_usb_error_count`: lines for *busid*
    or its hub port, plus host-wide lines that name no USB device at all (a
    controller storm affects every device on the host, A-21)."""
    return _dmesg_line_is_for(line, busid) or not _USB_DEVICE_PREFIX_RE.search(line)


async def dmesg_usb_error_count(
    transport: Any, *, tail: int = 60, busid: str | None = None, window_s: float | None = 600.0
) -> int:
    """Count recent real USB-enumeration errors in the host's dmesg tail.

    Benign "new … device … using dwc_otg" lines are NOT counted (see
    :data:`USB_DMESG_ERROR_RE`). 0 = a clean bus; >0 = a dwc_otg/USB error storm.
    With *busid*, a line about another device (``usb 1-1.3: error -71``) does
    not count, so an old error from another board on a quiet host does not mark
    this one unhealthy. Host-wide controller lines that name no device
    (``dwc_otg ... Timed out waiting for FSM``) still count: a present device on
    a storming host is not healthy.

    Only the last *window_s* seconds count (line timestamps vs ``/proc/uptime``,
    as in :func:`dmesg_host_controller_errors`), so one old ``Timed out waiting
    for FSM`` line in the tail does not keep every device on a quiet host from
    healing until it scrolls out. Lines with no timestamp, a host whose uptime
    can't be read, or ``window_s=None`` keep the old untimed tail.
    """
    cmd = f"echo uptime=$(cut -d' ' -f1 /proc/uptime); dmesg | tail -n {int(tail)}"
    try:
        res = await asyncio.wait_for(transport.exec(["bash", "-lc", cmd]), timeout=10)
    except Exception:  # noqa: BLE001 — can't read dmesg = treat as unknown/clean
        return 0
    out = getattr(res, "stdout", "") or ""
    m = _UPTIME_RE.search(out)
    uptime = float(m.group(1)) if m else None
    lines = [ln for ln in out.splitlines() if not ln.startswith("uptime=")]
    if uptime is not None and window_s is not None:
        now, window = uptime, window_s

        def _recent(ln: str) -> bool:
            ts = _DMESG_TS_RE.match(ln.strip())
            return not ts or now - float(ts.group(1)) <= window

        lines = [ln for ln in lines if _recent(ln)]
    if busid:
        lines = [ln for ln in lines if _dmesg_line_counts_for(ln, busid)]
    return len(USB_DMESG_ERROR_RE.findall("\n".join(lines)))


#: Prefix of the ``unavailable_reason`` written for a wedge — also the LIKE used
#: to clear ONLY wedge-flagged devices on recovery (never a device offlined for
#: another reason).
WEDGED_REASON_PREFIX = "host USB stack wedged"
#: Prefix of the device ``unavailable_reason`` written when a host came back but
#: a hub it needs stayed dark (:func:`mark_host_up_hubs_dark`).
HUB_DARK_REASON_PREFIX = "host up, hub not enumerated"

#: Prefix written when a stage fails because the DUT host is **network-unreachable**
#: (``No route to host`` / SSH connection drop) rather than USB-wedged. Unlike a
#: wedge this is NOT SSH-rebootable (the box is already off the network); it
#: self-recovers, so we only flag the devices ``temporary`` + ``retry_after`` and
#: let the reconciler's presence probe clear them once the host is back.
UNREACHABLE_REASON_PREFIX = "host unreachable"

#: Job states that mean a worker is still using the host (not yet drained).
_ACTIVE_STATES = ("assigned", "preparing", "flashing", "running")

#: A callable that actually reboots a host by id and returns True on success.
RebootFn = Callable[[str], Awaitable[Any]]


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


#: Prefix of the ``unavailable_reason`` written when ONE DUT left USB and the
#: host looked healthy (see :class:`~hil_controller.adapters.bench_stages.DutLostError`).
DUT_LOST_REASON_PREFIX = "DUT lost from USB"


async def mark_device_lost(
    db_path: str, device_id: str, detail: str = "", *, retry_s: int = 300
) -> str:
    """Flag ONE device unavailable/temporary after it vanished on its own.

    The host is not touched (no ``reboot_required``), so no auto-reboot follows.
    ``retry_after`` gives the reconciler's presence probe a later look; it only
    clears the flag once the board enumerates again (e.g. after a manual
    BOOT+RESET and reflash). A ``permanent`` flag is left alone.
    """
    reason = f"{DUT_LOST_REASON_PREFIX} — host healthy, not a wedge"
    if detail:
        reason += f" ({detail[:400]})"
    now = now_iso()
    retry_after = (datetime.now(UTC) + timedelta(seconds=retry_s)).isoformat()
    async with get_db(db_path) as db:
        await db.execute(
            "UPDATE devices SET status='unavailable', unavailable_kind='temporary', "
            "unavailable_reason=?, unavailable_since=COALESCE(unavailable_since, ?), "
            "retry_after=?, retry_attempts=0, last_checked_at=? "
            "WHERE id=? AND COALESCE(unavailable_kind, '') != 'permanent'",
            (reason, now, retry_after, now, device_id),
        )
        await db.commit()
    log.warning("device %s flagged lost (host not flagged): %s", device_id, reason)
    return reason


#: Prefix of the ``unavailable_reason`` written when a job's teardown OFF left
#: the DUT enumerated (its power switch did nothing).
POWER_INEFFECTIVE_REASON_PREFIX = "power_control_ineffective"


async def mark_device_power_ineffective(
    db_path: str, device_id: str, detail: str = "", *, retry_s: int = 900
) -> str:
    """Flag ONE device unavailable/temporary: its power-OFF did not drop it.

    Written by job teardown (on-demand power) so the broken switch is visible in
    ``/v1/targets`` and the next job does not land on it unnoticed. The host is
    not touched. The reconciler re-probes after ``retry_after`` and clears the
    flag once the device answers its presence probe (the board itself is fine;
    the flag is the notice). A ``permanent`` flag is left alone. A device with
    ``require_power_drop: false`` is never flagged (its teardown only logs).
    """
    reason = f"{POWER_INEFFECTIVE_REASON_PREFIX}: power-off at job teardown had no effect"
    if detail:
        reason += f" ({detail[:400]})"
    now = now_iso()
    retry_after = (datetime.now(UTC) + timedelta(seconds=retry_s)).isoformat()
    async with get_db(db_path) as db:
        await db.execute(
            "UPDATE devices SET status='unavailable', unavailable_kind='temporary', "
            "unavailable_reason=?, unavailable_since=COALESCE(unavailable_since, ?), "
            "retry_after=?, retry_attempts=0, last_checked_at=? "
            "WHERE id=? AND COALESCE(unavailable_kind, '') != 'permanent'",
            (reason, now, retry_after, now, device_id),
        )
        await db.commit()
    log.warning("device %s flagged: %s", device_id, reason)
    return reason


#: ``power_control`` values that mean "no power backend of its own besides the
#: solenoid channel" (the column is empty for solenoid devices on the bench).
_SOLENOID_POWER_CONTROL = ("", "solenoid")


async def always_on_peers(
    db_path: str, host_id: str, *, exclude_id: str = "", hub_feeds: frozenset[int] = frozenset()
) -> list[tuple[str, str | None]]:
    """``(serial_port, parent_hub_busid)`` of *host_id*'s other available devices
    that should be enumerated right now: no switchable channel of their own (no
    ``solenoid_channel``, or one that is a hub feed) and no other power backend
    (any ``power_control``: bridge port, Smart USB Hub port, or a future one).
    Wedge evidence for :func:`gather_wedge_evidence`. On-demand DUTs are idle-off
    by design and are never included, and neither is anything at one of the
    host's ``protected_usb_paths``, nor a device under an active lease (a job or
    learn run may hold it in a bootloader with no tty, or powered off). The
    parent hub comes from the record's ``hub_port_path`` (``None`` when it has
    none: such a peer never counts as wedge evidence).
    """
    from hil_controller.usb_protection import device_protected_hit, host_protected_usb_paths

    protected = await host_protected_usb_paths(db_path, host_id)
    async with get_db(db_path) as db:
        cur = await db.execute(
            "SELECT id, host_id, hub_host_id, solenoid_channel, serial_port, hub_port_path, "
            "power_control FROM devices WHERE (host_id=? OR hub_host_id=?) AND id != ? "
            "AND status='available' AND serial_port IS NOT NULL AND serial_port != '' "
            "AND id NOT IN (SELECT device_id FROM device_leases "
            "WHERE released_at IS NULL AND device_id IS NOT NULL)",
            (host_id, host_id, exclude_id),
        )
        rows = [dict(r) for r in await cur.fetchall()]
    out: dict[str, str | None] = {}
    for r in rows:
        ch = r["solenoid_channel"]
        if ch is not None and int(ch) not in hub_feeds:
            continue
        if str(r["power_control"] or "").strip() not in _SOLENOID_POWER_CONTROL:
            continue  # bridge port, um-hub, ...: switched on demand, idle-off is no evidence
        if device_protected_hit(r, protected):
            continue
        out[str(r["serial_port"])] = parent_hub_busid(_own_hub_port_path(r, host_id))
    return sorted(out.items())


def _own_hub_port_path(row: dict[str, Any], host_id: str) -> str | None:
    """The record's ``hub_port_path`` when it is a busid in *host_id*'s own sysfs.

    ``hub_port_path`` belongs to the device's hub host (``hub_host_id``, else
    ``host_id``). A DUT whose USB lives on another box (an esp-usbip-bridge
    port, attached to this host as a USB/IP receiver) has a path from that
    box's bus space, which never appears in this host's sysfs.
    """
    if (row.get("hub_host_id") or row.get("host_id")) != host_id:
        return None
    return row.get("hub_port_path")


async def always_on_peer_nodes(
    db_path: str, host_id: str, *, exclude_id: str = "", hub_feeds: frozenset[int] = frozenset()
) -> list[str]:
    """The serial nodes of :func:`always_on_peers`."""
    peers = await always_on_peers(db_path, host_id, exclude_id=exclude_id, hub_feeds=hub_feeds)
    return [node for node, _parent in peers]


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
            "retry_after=?, retry_attempts=0, last_checked_at=? "
            "WHERE (host_id=? OR hub_host_id=?) "
            # A human's permanent flag (dead board, needs BOOT+RESET, ...) is never
            # downgraded to a temporary host outage: recovery would then clear it.
            "AND COALESCE(unavailable_kind, '') != 'permanent' "
            # Nor is a flag about this one board (DUT lost, power switch had no
            # effect): clear_host_recovered would turn it into 'available'.
            "AND COALESCE(unavailable_reason, '') NOT LIKE ? "
            "AND COALESCE(unavailable_reason, '') NOT LIKE ?",
            (reason, now, retry_after, now, host_id, host_id,
             DUT_LOST_REASON_PREFIX + "%", POWER_INEFFECTIVE_REASON_PREFIX + "%"),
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
    """Clear ONLY the wedge-flagged devices on *host_id* back to available + host up.

    "Wedge-flagged" covers both the wedge reason and the "host up, hub not
    enumerated" reason a dark-hub power-up leaves (see
    :func:`mark_host_up_hubs_dark`): a later whole power-up clears either.
    """
    now = now_iso()
    async with get_db(db_path) as db:
        await db.execute(
            "UPDATE devices SET status='available', unavailable_kind=NULL, "
            "unavailable_reason=NULL, unavailable_since=NULL, retry_attempts=0, "
            "retry_after=NULL, last_checked_at=? "
            "WHERE (host_id=? OR hub_host_id=?) "
            "AND (unavailable_reason LIKE ? OR unavailable_reason LIKE ?)",
            (now, host_id, host_id, WEDGED_REASON_PREFIX + "%", HUB_DARK_REASON_PREFIX + "%"),
        )
        await db.execute(
            "UPDATE hosts SET status='available', last_seen_at=? WHERE id=?", (now, host_id)
        )
        await db.commit()
    log.warning("host %s recovered — wedge-flagged devices cleared to available", host_id)


async def usb_tree_snapshot(transport: Any) -> frozenset[str]:
    """The set of enumerated USB device busids (``1-1``, ``1-1.1.3``, ``usb1`` ...)
    from ``/sys/bus/usb/devices`` (interface entries ``1-1:1.0`` are dropped)."""
    try:
        res = await asyncio.wait_for(
            transport.exec(["ls", "-1", "/sys/bus/usb/devices"]), timeout=10
        )
    except Exception:  # noqa: BLE001 — unreadable = empty snapshot
        return frozenset()
    out = getattr(res, "stdout", "") or ""
    return frozenset(x.strip() for x in out.split() if x.strip() and ":" not in x)


#: Defaults for ``power_up: {mode: cascade}`` (see :func:`cascade_power_up`).
CASCADE_DEFAULTS: dict[str, Any] = {
    "min_passes": 2,
    "max_passes": 4,
    "settle_s": 3.0,
}


#: A power-up ``after_channels`` step handler: ``await hook(transport, step,
#: host_id=..., pass_no=...)``. ``step`` is the host's config dict for it
#: (``{"type": "<name>", ...}``). It runs after the channel presses of every
#: cascade pass, before the settle and the USB-tree snapshot. It may only switch
#: power ON (never off), and must leave ``protected_usb_paths`` alone.
PowerUpHook = Callable[..., Awaitable[Any]]

#: ``after_channels`` step types -> handler. Empty here on purpose: a smart-hub
#: power backend (e.g. the Unexpected Maker hub's ``POST /api/port?n=N&on=1``,
#: n = USB port - 1) registers itself with :func:`register_power_up_hook`, and a
#: host enables it in topology::
#:
#:     power_up:
#:       mode: cascade
#:       after_channels:
#:         - {type: <registered name>, ...step config...}
#:
#: A step that raises is recorded as ``failed: ...`` and retried by the next
#: pass; an unknown type is recorded as skipped. Either one on the LAST pass
#: makes the power-up fail (:attr:`PowerUpResult.ok`): a configured step that
#: never succeeded must not be reported as a good power-up.
POWER_UP_HOOKS: dict[str, PowerUpHook] = {}


def register_power_up_hook(step_type: str, hook: PowerUpHook) -> None:
    """Register the handler for ``power_up.after_channels`` steps of *step_type*."""
    POWER_UP_HOOKS[str(step_type)] = hook


@dataclass
class PowerUpResult:
    """Outcome of :func:`power_up_host` (and of :func:`reboot_host` once the host
    is back). ``ok`` = every expected hub enumerated. Truthy iff ``ok``.

    ``came_back`` is False only for a reboot whose host never answered again;
    a host that came back with a hub dark is ``came_back=True, ok=False``: a
    reboot cannot light that hub (e.g. its feed channel is off, or a smart hub
    booted with its ports off), so it must not be retried as a reboot.
    """

    came_back: bool = True
    mode: str = "sequential"
    channels: list[int] = field(default_factory=list)
    passes: int = 0
    expected_hubs: list[str] = field(default_factory=list)
    missing_hubs: list[str] = field(default_factory=list)
    hooks: list[dict[str, Any]] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    nodes: dict[str, bool] = field(default_factory=dict)
    #: ``power_control_ineffective`` messages: a channel whose OFF left its
    #: device enumerated (pressed back ON). Reported, not a failed power-up.
    power_off_ineffective: list[str] = field(default_factory=list)

    @property
    def failed_hooks(self) -> list[str]:
        """``after_channels`` steps whose last pass did not end ``ok``.

        An earlier pass may fail (a smart hub still booting) as long as the last
        one succeeds."""
        last: dict[str, dict[str, Any]] = {}
        for h in self.hooks:
            last[str(h.get("type"))] = h
        return [f"{t} ({h.get('status')})" for t, h in last.items() if h.get("status") != "ok"]

    @property
    def ok(self) -> bool:
        return self.came_back and not self.missing_hubs and not self.failed_hooks

    def __bool__(self) -> bool:
        return self.ok

    def describe(self) -> str:
        if not self.came_back:
            return "host did not come back"
        parts = [f"{self.mode} power-up over channels {self.channels}"]
        if self.passes:
            parts.append(f"{self.passes} pass(es)")
        if self.expected_hubs:
            if self.missing_hubs:
                parts.append(
                    f"hub(s) {', '.join(self.missing_hubs)} NOT enumerated "
                    f"(expected {', '.join(self.expected_hubs)})"
                )
            else:
                parts.append(f"hubs {', '.join(self.expected_hubs)} enumerated")
        failed = self.failed_hooks
        if failed:
            parts.append(f"after_channels step(s) FAILED: {', '.join(failed)}")
        else:
            retried = sorted({h["type"] for h in self.hooks if h.get("status") != "ok"})
            if retried:
                parts.append(f"after_channels step(s) ok after a retry: {', '.join(retried)}")
        if self.refused:
            parts.append(f"refused: {'; '.join(self.refused)}")
        if self.power_off_ineffective:
            parts.append("; ".join(self.power_off_ineffective))
        return "; ".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "came_back": self.came_back,
            "mode": self.mode,
            "channels": self.channels,
            "passes": self.passes,
            "expected_hubs": self.expected_hubs,
            "missing_hubs": self.missing_hubs,
            "hooks": self.hooks,
            "refused": self.refused,
            "nodes": self.nodes,
            "power_off_ineffective": self.power_off_ineffective,
            "summary": self.describe(),
        }


async def _run_after_channels(
    transport: Any,
    steps: Sequence[dict[str, Any]],
    *,
    host_id: str | None,
    pass_no: int,
    report: list[dict[str, Any]] | None,
) -> bool:
    """Run every step for pass *pass_no*; True when all of them ran ``ok``."""
    all_ok = True
    for step in steps:
        stype = str((step or {}).get("type") or "")
        hook = POWER_UP_HOOKS.get(stype)
        entry: dict[str, Any] = {"type": stype, "pass": pass_no}
        if hook is None:
            log.warning(
                "power-up pass %d: after_channels step %r has no registered handler; skipped",
                pass_no, stype,
            )
            entry["status"] = "skipped: no handler registered"
            all_ok = False
        else:
            try:
                await hook(transport, dict(step), host_id=host_id, pass_no=pass_no)
                entry["status"] = "ok"
            except Exception as exc:  # noqa: BLE001 — keep going; the next pass retries
                log.warning("power-up pass %d: after_channels %s failed: %s", pass_no, stype, exc)
                entry["status"] = f"failed: {exc}"
                all_ok = False
        if report is not None:
            report.append(entry)
    return all_ok


async def cascade_power_up(
    transport: Any,
    *,
    channels: Sequence[int],
    uhubctl: Sequence[dict[str, Any]] = (),
    after_channels: Sequence[dict[str, Any]] = (),
    min_passes: int = 2,
    max_passes: int = 4,
    settle_s: float = 3.0,
    turn_on_cmd: str = "~/turn_on.sh",
    host_id: str | None = None,
    protected_usb_paths: Sequence[str] = (),
    report: list[dict[str, Any]] | None = None,
    refused: list[str] | None = None,
) -> list[frozenset[str]]:
    """Bring a cascaded hub tree up: enable every hub port in order, then again.

    A downstream hub section only enumerates once every port of the hub above it
    is enabled (rpi-hil003: the 7-port hub is two Genesys hubs, 1-1 and 1-1.1,
    and the Maker smart hub hangs off 1-1.1.1). So one pass is never enough.
    Each pass turns on every channel in ``channels`` in the given order, then
    runs every ``after_channels`` step (see :data:`POWER_UP_HOOKS`), then every
    ``uhubctl`` hub port (``{"hub": "1-1.1", "ports": [1, 2, ...]}``) for hubs
    that have enumerated, waits ``settle_s`` and snapshots the USB tree. A
    ``uhubctl`` port that is one of ``protected_usb_paths`` is never switched.
    It runs at least ``min_passes`` passes and keeps going until a pass leaves
    the tree unchanged, up to ``max_passes``. A ``uhubctl`` hub's ports are
    switched in the pass after the hub first shows up, so a hub that first
    enumerates in the last allowed pass gets ONE extra pass for its step. Only
    ON actions: nothing is switched off. Returns the snapshots.
    """
    from hil_controller.usb_protection import protected_hit

    snapshots: list[frozenset[str]] = []
    limit = max(1, int(max_passes))
    uhub_ids = [str(h.get("hub") or "") for h in uhubctl if h.get("hub")]
    stepped: set[str] = set()  # uhubctl hubs whose ports have been switched on
    n = 0
    while True:
        n += 1
        for ch in channels:
            try:
                await transport.exec(["bash", "-lc", f"{turn_on_cmd} {int(ch)}"])
            except Exception as exc:  # noqa: BLE001 — keep going; the next pass retries
                log.warning("power-up pass %d: turn_on ch %s failed: %s", n, ch, exc)
        hooks_ok = await _run_after_channels(
            transport, after_channels, host_id=host_id, pass_no=n, report=report
        )
        tree: frozenset[str] = frozenset()
        if uhubctl:
            tree = snapshots[-1] if snapshots else await usb_tree_snapshot(transport)
        for hub in uhubctl:
            hub_id = str(hub.get("hub") or "")
            if not hub_id or hub_id not in tree:
                log.info("power-up pass %d: hub %s not enumerated yet; next pass", n, hub_id)
                continue
            stepped.add(hub_id)
            for port in hub.get("ports") or []:
                target = f"{hub_id}.{int(port)}"
                if protected_hit(target, protected_usb_paths):
                    msg = f"uhubctl {target}: protected USB path, never switched"
                    log.warning("power-up pass %d: %s", n, msg)
                    if refused is not None and msg not in refused:
                        refused.append(msg)
                    continue
                try:
                    await transport.exec(
                        ["sudo", "-n", "uhubctl", "-l", hub_id, "-p", str(int(port)), "-a", "on"]
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning("power-up pass %d: uhubctl %s port %s failed: %s",
                                n, hub_id, port, exc)
        if settle_s > 0:
            await asyncio.sleep(settle_s)
        snap = await usb_tree_snapshot(transport)
        changed = not snapshots or snap != snapshots[-1]
        snapshots.append(snap)
        log.warning("power-up pass %d: %d USB devices%s", n, len(snap),
                    "" if changed else " (unchanged)")
        # A failed after_channels step (e.g. the smart hub still booting) gets
        # another pass even when the tree is stable, up to max_passes.
        pending = [h for h in uhub_ids if h in snap and h not in stepped]
        if n >= min_passes and not changed and hooks_ok and not pending:
            break
        if n >= limit:
            if pending and n == limit:
                log.warning(
                    "power-up: uhubctl hub(s) %s enumerated in the last pass; one more pass "
                    "for their ports", ", ".join(pending),
                )
                continue
            break
    return snapshots


def expected_hubs_for(power_up: dict[str, Any], derived: Sequence[str] = ()) -> list[str]:
    """Hubs that must be enumerated after a power-up: ``power_up.expect_hubs``
    plus *derived* (the parent hubs of always-on devices), de-duplicated."""
    explicit = power_up.get("expect_hubs") or []
    if isinstance(explicit, str):
        explicit = [explicit]
    return list(dict.fromkeys(str(h) for h in [*explicit, *derived] if h))


async def power_up_host(
    transport: Any,
    *,
    channel_nodes: Sequence[tuple[int, str]] = (),
    hub_feed_channels: Sequence[int] = (),
    power_up: dict[str, Any] | None = None,
    device_nodes: Sequence[str] = (),
    expect_hubs: Sequence[str] = (),
    protected_usb_paths: Sequence[str] = (),
    host_id: str | None = None,
    turn_on_cmd: str = "~/turn_on.sh",
    turn_off_cmd: str = "~/turn_off.sh",
    poll_s: int = 5,
    channel_settle_s: int = 20,
    solenoid_timing: Any = None,
    unverified_off_channels: Sequence[int] = (),
) -> PowerUpResult:
    """Bring a host's USB tree up and verify it: after a reboot (auto or manual)
    or on demand (``POST /v1/hosts/{id}/power-up``, MCP ``power_up_host``).

    Never switches a hub-feed channel and never switches anything OFF in
    cascade mode. ``power_up`` picks the mode:

    * ``{"mode": "sequential"}`` (default): one device channel at a time, on ->
      wait for its node + dmesg check -> off again (the on-demand idle state).
    * ``{"mode": "cascade", "order": [...], "after_channels": [...],
      "uhubctl": [...], "expect_hubs": [...], "min_passes": 2, "max_passes": 4,
      "settle_s": 3}``: :func:`cascade_power_up` over ``order`` (default: the
      device channels sorted; hub feeds dropped even if listed), then a passive
      presence check of ``device_nodes`` and the channel nodes. Ports stay on.

    Then every expected hub (``power_up.expect_hubs`` plus *expect_hubs*, e.g.
    rpi-hil003's ``1-1``, ``1-1.1`` and the ch0-fed ``1-1.1.1``) is checked in
    sysfs. A dark hub is a failed power-up (``ok=False``), listed in
    ``missing_hubs``: a hub-feed channel is only ever *verified* ON by its hub
    enumerating, never pressed.

    In sequential mode each channel's OFF is verified (its node must leave the
    bus and stay gone), except ``unverified_off_channels`` (a device there has
    ``require_power_drop: false``).
    """
    feeds = {int(c) for c in hub_feed_channels}
    unverified_off = {int(c) for c in unverified_off_channels}
    power_up = dict(power_up or {})
    mode = str(power_up.get("mode") or "sequential").lower()
    device_channels = [(int(ch), node) for ch, node in channel_nodes if int(ch) not in feeds]
    result = PowerUpResult(mode=mode)
    result.expected_hubs = expected_hubs_for(power_up, expect_hubs)

    async def _exec(argv: list[str]) -> Any:
        return await transport.exec(argv)

    if mode == "cascade":
        order = power_up.get("order")
        channels = (
            [int(c) for c in order] if order else sorted({c for c, _ in device_channels})
        )
        dropped = [c for c in channels if c in feeds]
        if dropped:
            log.warning("power-up: cascade skips hub-feed channel(s) %s", dropped)
        channels = [c for c in channels if c not in feeds]
        result.channels = channels
        opts = {**CASCADE_DEFAULTS, **power_up}
        log.warning("power-up: cascade over channels %s", channels)
        snaps = await cascade_power_up(
            transport,
            channels=channels,
            uhubctl=list(power_up.get("uhubctl") or []),
            after_channels=list(power_up.get("after_channels") or []),
            min_passes=int(opts["min_passes"]),
            max_passes=int(opts["max_passes"]),
            settle_s=float(opts["settle_s"]),
            turn_on_cmd=turn_on_cmd,
            host_id=host_id,
            protected_usb_paths=protected_usb_paths,
            report=result.hooks,
            refused=result.refused,
        )
        result.passes = len(snaps)
        nodes = list(dict.fromkeys([*(n for _, n in device_channels if n), *device_nodes]))
        for node in nodes:
            found = await _node_present(transport, node)
            result.nodes[node] = found
            log.warning("power-up (cascade): %s present=%s", node, found)
    else:
        result.channels = [c for c, _ in device_channels]
        log.warning(
            "power-up: sequential per-channel bring-up (%d channels)", len(device_channels)
        )
        for ch, node in device_channels:
            try:
                await _exec(["bash", "-lc", f"{turn_on_cmd} {ch}"])
            except Exception as exc:  # noqa: BLE001 — keep going; report what we can
                log.warning("recovery: turn_on ch %s failed: %s", ch, exc)
                continue
            present = False
            for _ in range(max(1, channel_settle_s // poll_s)):
                await asyncio.sleep(poll_s)
                if await _node_present(transport, node):
                    present = True
                    break
            errs = await dmesg_usb_error_count(transport)
            result.nodes[node] = present
            log.warning("recovery ch %s: present=%s dmesg_usb_errors=%s", ch, present, errs)
            # On-demand: leave the channel OFF again; a job powers its own channel.
            # A device that enumerated must then leave the bus: if it doesn't,
            # the OFF had no effect and the channel goes back ON (reported).
            try:
                if present and node and ch not in unverified_off:
                    msg = await turn_off_verified(
                        transport,
                        channel=ch,
                        node=node,
                        turn_on_cmd=turn_on_cmd,
                        turn_off_cmd=turn_off_cmd,
                        timing=solenoid_timing,
                    )
                    if msg:
                        result.power_off_ineffective.append(msg)
                else:
                    await _exec(
                        ["bash", "-lc", turn_off_command(turn_off_cmd, ch, solenoid_timing)]
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning("recovery: turn_off ch %s failed: %s", ch, exc)

    for hub in result.expected_hubs:
        state, detail = await _node_state(transport, f"/sys/bus/usb/devices/{hub}")
        if state is not True:
            result.missing_hubs.append(hub)
            log.error(
                "power-up: expected hub %s is NOT enumerated%s", hub,
                f" ({detail})" if detail else "",
            )
    log.warning("power-up result: %s", result.describe())
    return result


async def reboot_host(
    transport: Any,
    *,
    channel_nodes: list[tuple[int, str]] | None = None,
    hub_feed_channels: Sequence[int] = (),
    power_up: dict[str, Any] | None = None,
    device_nodes: Sequence[str] = (),
    expect_hubs: Sequence[str] = (),
    protected_usb_paths: Sequence[str] = (),
    host_id: str | None = None,
    turn_on_cmd: str = "~/turn_on.sh",
    turn_off_cmd: str = "~/turn_off.sh",
    solenoid_timing: Any = None,
    unverified_off_channels: Sequence[int] = (),
    wait_back_s: int = 240,
    poll_s: int = 5,
    channel_settle_s: int = 20,  # upper bound of the per-channel appearance window (polled)
) -> PowerUpResult | bool:
    """Cold-reboot a DUT host, then :func:`power_up_host`. Never touches hub feeds.

    ``channel_nodes`` is ``[(solenoid_channel, by_path_node), ...]`` for the
    host's device records. There is no blind ``all_off``/``all_on``: a host's
    channels can feed whole hubs (rpi-hil003 ch0 powers a 10-port hub), so the
    controller only presses channels that belong to device records, and never
    one listed in ``hub_feed_channels``.

    Nothing is switched off before the reboot: the reboot re-enumerates USB by
    itself. ``power_up: {pre_off: true}`` opts in to pressing OFF on each device
    channel (never a feed) first, for a quiet bus during boot. Default off.

    Returns False when the host never came back, else the :class:`PowerUpResult`
    (truthy iff every expected hub enumerated).
    """
    feeds = {int(c) for c in hub_feed_channels}
    power_up = dict(power_up or {})
    device_channels: list[tuple[int, str]] = []
    for ch, node in channel_nodes or []:
        if int(ch) in feeds:
            log.warning("host reboot: ch %s %s; left as found", ch, HUB_FEED_NOTE)
            continue
        device_channels.append((int(ch), node))

    async def _exec(argv: list[str]) -> Any:
        return await transport.exec(argv)

    if power_up.get("pre_off"):
        log.warning(
            "host reboot: pre_off: powering off %d device channel(s) %s (hub feeds %s untouched)",
            len(device_channels), [c for c, _ in device_channels], sorted(feeds),
        )
        for ch, _node in device_channels:
            try:
                await _exec(["bash", "-lc", turn_off_command(turn_off_cmd, ch, solenoid_timing)])
            except Exception as exc:  # noqa: BLE001 — best effort; reboot is what matters
                log.warning("turn_off ch %s before reboot failed (continuing): %s", ch, exc)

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

    log.warning("host reboot: back up; powering up USB")
    return await power_up_host(
        transport,
        channel_nodes=device_channels,
        hub_feed_channels=sorted(feeds),
        power_up=power_up,
        device_nodes=device_nodes,
        expect_hubs=expect_hubs,
        protected_usb_paths=protected_usb_paths,
        host_id=host_id,
        turn_on_cmd=turn_on_cmd,
        turn_off_cmd=turn_off_cmd,
        poll_s=poll_s,
        channel_settle_s=channel_settle_s,
        solenoid_timing=solenoid_timing,
        unverified_off_channels=unverified_off_channels,
    )


async def mark_host_up_hubs_dark(
    db_path: str, host_id: str, result: PowerUpResult, *, retry_s: int = 300
) -> str:
    """The host answered again but its power-up left a hub dark.

    Another reboot cannot light that hub (its feed channel is off, or a smart
    hub booted with its ports off), so the host is NOT left ``reboot_required``:
    that would reboot it in a loop. The host goes back to ``available``; its
    wedge-flagged devices stay ``unavailable``/``temporary`` with a reason
    naming the dark hub(s), and the reconciler's presence probe clears each one
    once it enumerates again. ``permanent`` flags are left alone.
    """
    reason = f"{HUB_DARK_REASON_PREFIX}: {', '.join(result.missing_hubs)} — {result.describe()}"
    now = now_iso()
    retry_after = (datetime.now(UTC) + timedelta(seconds=retry_s)).isoformat()
    async with get_db(db_path) as db:
        await db.execute(
            "UPDATE devices SET unavailable_reason=?, retry_after=?, retry_attempts=0, "
            "last_checked_at=? WHERE (host_id=? OR hub_host_id=?) AND unavailable_reason LIKE ? "
            "AND COALESCE(unavailable_kind, '') != 'permanent'",
            (reason[:600], retry_after, now, host_id, host_id, WEDGED_REASON_PREFIX + "%"),
        )
        await db.execute(
            "UPDATE hosts SET status='available', last_seen_at=? WHERE id=?", (now, host_id)
        )
        await db.commit()
    log.error("host %s is back, but %s", host_id, reason)
    return reason


async def apply_power_up_result(db_path: str, host_id: str, result: PowerUpResult) -> str:
    """Record a power-up outcome for a host that is (or was) ``reboot_required``.

    ``ok`` -> :func:`clear_host_recovered` (wedge-flagged devices back to
    available). Came back with a hub dark -> :func:`mark_host_up_hubs_dark`.
    Returns a one-line summary.
    """
    if result.ok:
        await clear_host_recovered(db_path, host_id)
        return f"host {host_id} recovered: {result.describe()}"
    if result.came_back:
        return await mark_host_up_hubs_dark(db_path, host_id, result)
    return f"host {host_id}: {result.describe()}"


async def recover_wedged_hosts(
    db_path: str,
    *,
    reboot_fn: RebootFn,
    enabled: bool,
) -> list[str]:
    """For each ``reboot_required`` host: drain → (if enabled) reboot → clear.

    ``reboot_fn`` returns False (never came back: left flagged for the next
    pass), True (back and up), or a :class:`PowerUpResult`. A result that came
    back with a hub dark is NOT retried as a reboot (that would loop): see
    :func:`mark_host_up_hubs_dark`.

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
                "HIL_AUTO_HOST_REBOOT is off — reboot it manually, then run "
                "POST /v1/hosts/%s/power-up (it powers USB up and clears the flag)",
                host_id,
                host_id,
            )
            continue
        log.warning("host %s: auto-rebooting to clear wedged USB stack", host_id)
        outcome: PowerUpResult | bool = False
        try:
            outcome = await reboot_fn(host_id)
        except Exception:  # noqa: BLE001
            log.exception("auto host reboot failed for %s", host_id)
        if isinstance(outcome, PowerUpResult):
            await apply_power_up_result(db_path, host_id, outcome)
            if outcome.ok:
                recovered.append(host_id)
        elif outcome:
            await clear_host_recovered(db_path, host_id)
            recovered.append(host_id)
        else:
            log.error("host %s reboot did not complete; left flagged for next pass", host_id)
    return recovered


@dataclass
class HostPowerPlan:
    """Everything :func:`power_up_host` / :func:`reboot_host` need for one host,
    read from the DB (see :func:`host_power_plan`)."""

    host_id: str
    hub_feed_channels: list[int] = field(default_factory=list)
    power_up: dict[str, Any] = field(default_factory=dict)
    #: ``(solenoid_channel, serial_node)`` of device records, hub feeds excluded.
    channel_nodes: list[tuple[int, str]] = field(default_factory=list)
    #: Serial nodes of always-powered devices (no own channel, or a hub-feed one).
    device_nodes: list[str] = field(default_factory=list)
    #: Parent hubs of those always-powered devices: must enumerate after power-up.
    derived_hubs: list[str] = field(default_factory=list)
    protected_usb_paths: list[str] = field(default_factory=list)
    #: The host's solenoid press timings (None = defaults).
    solenoid_timing: Any = None
    #: Device channels whose OFF is not verified (a device there has
    #: ``require_power_drop: false``).
    unverified_off_channels: list[int] = field(default_factory=list)

    def kwargs(self) -> dict[str, Any]:
        return {
            "solenoid_timing": self.solenoid_timing,
            "unverified_off_channels": list(self.unverified_off_channels),
            "channel_nodes": list(self.channel_nodes),
            "hub_feed_channels": list(self.hub_feed_channels),
            "power_up": dict(self.power_up),
            "device_nodes": list(self.device_nodes),
            "expect_hubs": list(self.derived_hubs),
            "protected_usb_paths": list(self.protected_usb_paths),
            "host_id": self.host_id,
        }


async def host_power_plan(db_path: str, host_id: str) -> HostPowerPlan:
    """Build the :class:`HostPowerPlan` for *host_id* from its host + device rows.

    Device channels exclude hub feeds. Devices addressing a protected USB path
    are left out entirely (never probed, never a hub to expect).
    """
    from hil_controller.adapters.solenoid_hub import host_solenoid_timing
    from hil_controller.usb_protection import device_protected_hit, host_protected_usb_paths

    feeds, power_up = await host_power_layout(db_path, host_id)
    protected = await host_protected_usb_paths(db_path, host_id)
    timing = await host_solenoid_timing(db_path, host_id)
    async with get_db(db_path) as db:
        cur = await db.execute(
            "SELECT * FROM devices WHERE host_id=? OR hub_host_id=?", (host_id, host_id)
        )
        rows = [dict(r) for r in await cur.fetchall()]
    from hil_controller.adapters.power_verify import resolve_require_power_drop

    channels: dict[int, str] = {}
    unverified: set[int] = set()
    nodes: list[str] = []
    hubs: list[str] = []
    for r in sorted(rows, key=lambda r: str(r["id"])):
        if device_protected_hit(r, protected):
            continue
        if (r.get("power_control") or "").startswith("bridge-port"):
            continue
        ch = r["solenoid_channel"]
        node = r["serial_port"] or ""
        if ch is not None and int(ch) not in feeds:
            channels.setdefault(int(ch), node)  # several records can share a channel
            if not resolve_require_power_drop(None, r):
                unverified.add(int(ch))
            continue
        if node:
            nodes.append(node)
        # Only an available record on this host's own bus can name a hub that
        # must enumerate here (a stale or bridge-side path would be a phantom).
        if r.get("status") != "available":
            continue
        parent = parent_hub_busid(_own_hub_port_path(r, host_id))
        if parent and not parent.startswith("usb"):
            hubs.append(parent)
    return HostPowerPlan(
        host_id=host_id,
        hub_feed_channels=sorted(feeds),
        power_up=power_up,
        channel_nodes=sorted(channels.items()),
        device_nodes=sorted(set(nodes)),
        derived_hubs=sorted(set(hubs)),
        protected_usb_paths=protected,
        solenoid_timing=timing,
        unverified_off_channels=sorted(unverified),
    )
