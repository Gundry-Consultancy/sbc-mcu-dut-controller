"""Client + power backend for an ESP32 USB/IP bridge (esp-usbip-bridge firmware).

The bridge is a microcontroller, not a Linux box: it exports the USB devices on
its host port over standard USB/IP (TCP 3240) and serves a small HTTP controller
API on port 80. There is no shell, so nothing here goes through ``exec``; every
call is an HTTP request. Contract (esp-usbip-bridge README, "Controller API")::

    GET  /ping                         {"ok": true}
    GET  /api/info                     hostname, board_id, target, version, auth_required, ...
    GET  /api/capabilities             1.x feature versions; 404 = pre-1.0 (bridge_capabilities.py)
    GET  /api/usb/devices              every exported device (busid = Linux port path)
    GET  /api/usb/devices/{busid}      one device; 404 when absent (presence check)
    GET  /api/usb/hubs                 hubs, power_switching (per-port|ganged|none), ports
    POST /api/ports/{port}/on|off      body {"force": bool}
    POST /api/ports/{port}/cycle       body {"off_ms": int, "force": bool}; runs async

Errors are ``{"ok": false, "error": "..."}`` with 400 (bad input), 401
(token required), 404 (unknown hub/port/device), 409 (hub not per-port switched,
or the port leads to another hub, and ``force`` not set) or 503 (busy/timeout).

busids are Linux-style port paths that stay stable across re-enumeration
(``1-1`` root port, ``1-1.3`` port 3 of the hub on it), so a DUT's
``hub_port_path`` is both its USB/IP busid and the hub port that powers it.

The bridge's I2C strand mux speaks the sbc-dut-analog-mux-api contract, so it is
driven by the existing :class:`~hil_controller.adapters.analog_mux.AnalogMuxAdapter`
pointed at :attr:`EspUsbipBridgeClient.base_url` (see
:func:`hil_controller.hosts.esp_bridge.resolve_aux_interface`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

import httpx

from hil_controller.adapters.power_verify import (
    ABSENT_CONFIRM_S,
    PowerOffIneffectiveError,
    await_absent,
)

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 10.0

#: ``devices.power_control`` values that select bridge hub-port power. The
#: ``:force`` form passes ``force: true`` so the bridge switches a port on a hub
#: that does not report per-port power switching (ganged/none) — only useful
#: when the operator knows the hub really does switch that port.
POWER_CONTROL_BRIDGE_PORT = "bridge-port"
POWER_CONTROL_BRIDGE_PORT_FORCE = "bridge-port:force"


class EspBridgeError(RuntimeError):
    """A bridge API call failed (transport error or non-2xx response)."""

    def __init__(self, message: str, *, status: int | None = None, error: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.error = error


class EspBridgeAuthError(EspBridgeError):
    """401: the bridge has a token set and the request did not carry it."""


class EspBridgeNotFoundError(EspBridgeError):
    """404: unknown hub, port or device."""


class EspBridgeNotSwitchableError(EspBridgeError):
    """409: the hub is not per-port switched (or the port feeds another hub)."""


class EspBridgeBusyError(EspBridgeError):
    """503: the bridge's USB host is busy or the request timed out."""


_STATUS_ERRORS: dict[int, type[EspBridgeError]] = {
    401: EspBridgeAuthError,
    404: EspBridgeNotFoundError,
    409: EspBridgeNotSwitchableError,
    503: EspBridgeBusyError,
}


def is_mdns_name(addr: str | None) -> bool:
    """True for a multicast-DNS name (``usbip-s31-d19bee.local``), the way bridges
    are addressed so a DHCP lease change does not matter."""
    return (addr or "").strip().lower().rstrip(".").endswith(".local")


#: Resolution timeout. mDNS answers on the LAN in milliseconds; a name that is
#: gone should not hold a page or a job for long.
RESOLVE_TIMEOUT_S = 3.0


async def resolve_ipv4(name: str, *, timeout_s: float = RESOLVE_TIMEOUT_S) -> list[str]:
    """IPv4 addresses for ``name`` from the controller's resolver ([] on failure).

    On the bench controller (Linux + nss-mdns: ``hosts: files mdns4_minimal
    [NOTFOUND=return] dns``) this resolves ``*.local`` the same way httpx and
    ``usbip attach`` do. IPv4 only: USB/IP attach and the vhci records use v4.
    Never raises.
    """
    import socket

    host = (name or "").strip().rstrip(".")
    if not host:
        return []
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, None, family=socket.AF_INET, type=socket.SOCK_STREAM),
            timeout=timeout_s,
        )
    except (TimeoutError, OSError, UnicodeError):
        return []
    out: list[str] = []
    for info in infos:
        ip = str(info[4][0])
        if ip not in out:
            out.append(ip)
    return out


def bridge_base_url(addr: str, api_url: str | None = None) -> str:
    """HTTP base URL for a bridge: explicit ``api_url``, else ``http://<addr>``."""
    url = (api_url or "").strip() or (addr or "").strip()
    if not url:
        raise ValueError("esp-usbip-bridge host needs an addr or api_url")
    if "://" not in url:
        url = f"http://{url}"
    return url.rstrip("/")


class EspUsbipBridgeClient:
    """Async client for one bridge's HTTP controller API."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token or None
        self._timeout = timeout_s
        self._client = client  # injectable for tests (httpx.MockTransport)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        content: bytes | None = None,
        timeout_s: float | None = None,
    ) -> Any:
        url = self.base_url + path
        timeout = self._timeout if timeout_s is None else timeout_s
        headers = self._headers()
        if content is not None:
            headers["Content-Type"] = "application/octet-stream"
        try:
            if self._client is not None:
                resp = await self._client.request(
                    method, url, headers=headers, json=json, content=content, timeout=timeout
                )
            else:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    resp = await client.request(
                        method, url, headers=headers, json=json, content=content
                    )
        except httpx.HTTPError as exc:
            raise EspBridgeError(f"{method} {url} failed: {exc}") from exc
        if resp.status_code >= 400:
            error = ""
            try:
                body = resp.json()
                if isinstance(body, dict):
                    error = str(body.get("error") or "")
            except Exception:  # noqa: BLE001 - a non-JSON error body still maps by status
                error = resp.text[:200]
            cls = _STATUS_ERRORS.get(resp.status_code, EspBridgeError)
            raise cls(
                f"{method} {url} -> HTTP {resp.status_code}: {error or resp.text[:200]}",
                status=resp.status_code,
                error=error,
            )
        try:
            return resp.json()
        except Exception:  # noqa: BLE001 - a 2xx with no/invalid JSON is still success
            return {}

    # ------------------------------------------------------------------ #
    # discovery / health                                                  #
    # ------------------------------------------------------------------ #

    async def ping(self) -> bool:
        """True when ``GET /ping`` answers ``{"ok": true}``; never raises."""
        try:
            body = await self._request("GET", "/ping")
        except EspBridgeError:
            return False
        return bool(isinstance(body, dict) and body.get("ok"))

    async def info(self) -> dict[str, Any]:
        body = await self._request("GET", "/api/info")
        return body if isinstance(body, dict) else {}

    async def capabilities(self) -> dict[str, Any] | None:
        """``GET /api/capabilities``; ``None`` on 404 (a pre-1.0 bridge).

        Interpret it with :mod:`hil_controller.adapters.bridge_capabilities`,
        which gates on feature versions, never the firmware commit.
        """
        try:
            body = await self._request("GET", "/api/capabilities")
        except EspBridgeNotFoundError:
            return None
        return body if isinstance(body, dict) else {}

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        content: bytes | None = None,
        timeout_s: float | None = None,
    ) -> Any:
        """Raw API call (used by the on-bridge rescue adapter); errors map by status."""
        return await self._request(method, path, json=json, content=content, timeout_s=timeout_s)

    # ------------------------------------------------------------------ #
    # USB devices + hubs                                                  #
    # ------------------------------------------------------------------ #

    async def devices(self) -> list[dict[str, Any]]:
        body = await self._request("GET", "/api/usb/devices")
        return list((body or {}).get("devices") or []) if isinstance(body, dict) else []

    async def device(self, busid: str) -> dict[str, Any] | None:
        """One device, or ``None`` when the bridge answers 404 (not enumerated)."""
        try:
            body = await self._request("GET", f"/api/usb/devices/{busid}")
        except EspBridgeNotFoundError:
            return None
        return body if isinstance(body, dict) else {}

    async def device_present(self, busid: str) -> bool:
        """Presence check: 200 → True, 404 → False; other errors raise."""
        return await self.device(busid) is not None

    async def hubs(self) -> list[dict[str, Any]]:
        body = await self._request("GET", "/api/usb/hubs")
        return list((body or {}).get("hubs") or []) if isinstance(body, dict) else []

    async def claims(self) -> dict[str, Any] | None:
        """``GET /api/usb/claims`` — interface-claim / channel-pressure accounting.

        ``None`` when the bridge firmware predates the endpoint (404), so
        callers degrade gracefully against older deployments.
        """
        try:
            body = await self._request("GET", "/api/usb/claims")
        except EspBridgeNotFoundError:
            return None
        return body if isinstance(body, dict) else {}

    # ------------------------------------------------------------------ #
    # hub port power                                                      #
    # ------------------------------------------------------------------ #

    async def port_on(self, port: str, *, force: bool = False) -> dict[str, Any]:
        return dict(await self._request("POST", f"/api/ports/{port}/on", json={"force": force}))

    async def port_off(self, port: str, *, force: bool = False) -> dict[str, Any]:
        return dict(await self._request("POST", f"/api/ports/{port}/off", json={"force": force}))

    async def port_cycle(
        self, port: str, *, off_ms: int = 1000, force: bool = False
    ) -> dict[str, Any]:
        """Bridge-side off/wait/on. Asynchronous on the bridge: poll presence after."""
        return dict(
            await self._request(
                "POST", f"/api/ports/{port}/cycle", json={"off_ms": int(off_ms), "force": force}
            )
        )


def find_hub_port(
    hubs: list[dict[str, Any]], port_path: str
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """``(hub, port)`` from a ``/api/usb/hubs`` listing whose port path is ``port_path``."""
    for hub in hubs:
        for port in hub.get("ports") or []:
            if port.get("path") == port_path:
                return hub, port
    return None


def describe_channel_exhaustion(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    *,
    recent_ms: int = 120_000,
) -> str | None:
    """One actionable line when the bridge reports USB host-channel exhaustion.

    ``before``/``after`` are ``/api/usb/claims`` snapshots taken around the
    failed operation (either may be ``None``: old firmware, or the probe
    itself failed). Exhaustion is reported when the bridge's exhaustion
    counter grew during the operation, or — with no ``before`` snapshot —
    when the last exhaustion was recent (``recent_ms``). A generic EIO with
    no exhaustion evidence returns ``None`` so callers do not mislabel it.
    """
    totals = (after or {}).get("totals") or {}
    events = int(totals.get("exhaustion_events") or 0)
    if events <= 0:
        return None
    if before is not None:
        before_events = int(((before.get("totals") or {}).get("exhaustion_events")) or 0)
        if events <= before_events:
            return None
    else:
        ms_ago = totals.get("last_exhaustion_ms_ago")
        if ms_ago is None or int(ms_ago) > recent_ms:
            return None
    holders = sorted(
        ((after or {}).get("devices") or []),
        key=lambda d: int(d.get("claimed_endpoints") or 0),
        reverse=True,
    )
    held = ", ".join(
        f"{d.get('busid')} ({int(d.get('claimed_endpoints') or 0)} eps"
        + (", in flight" if int(d.get("in_flight") or 0) > 0 else "")
        + ")"
        for d in holders
        if int(d.get("claimed_endpoints") or 0) > 0
    )
    est = totals.get("estimated_channels_in_use")
    total = totals.get("channels_total")
    busid = str(totals.get("last_exhaustion_busid") or "").strip()
    parts = ["bridge USB host channels exhausted"]
    if busid:
        parts.append(f"while claiming for {busid}")
    if est is not None and total is not None:
        parts.append(f"(~{est}/{total} channels held)")
    msg = " ".join(parts)
    if held:
        msg += f"; holders: {held}"
    return msg + " — end another session or power off an unused port, then retry"


# --------------------------------------------------------------------------- #
# power_control: bridge-port                                                  #
# --------------------------------------------------------------------------- #


def bridge_power_force(device: dict[str, Any]) -> bool | None:
    """Parse ``device.power_control``: None = not bridge power, else the force flag."""
    value = str(device.get("power_control") or "").strip().lower()
    if value == POWER_CONTROL_BRIDGE_PORT:
        return False
    if value == POWER_CONTROL_BRIDGE_PORT_FORCE:
        return True
    return None


def uses_bridge_port_power(device: dict[str, Any]) -> bool:
    """True when the device is powered via its bridge hub port (and has a port path)."""
    return bridge_power_force(device) is not None and bool(device.get("hub_port_path"))


class BridgePortPower:
    """Power one DUT through the bridge hub port that feeds it.

    ``port`` is the DUT's ``hub_port_path`` — on the bridge the port path and the
    device busid are the same string. Presence is ``GET /api/usb/devices/{busid}``
    (200 present / 404 absent), the bridge equivalent of the SSH hosts'
    ``test -e /sys/bus/usb/devices/<busid>``.

    A 409 from the bridge means the hub does not report per-port power switching
    (many cheap hubs are ganged, e.g. GL850G) or the port feeds another hub; it is
    re-raised as :class:`EspBridgeNotSwitchableError` with a hint to opt in to
    ``power_control: bridge-port:force`` only if the hub really switches it.
    """

    def __init__(
        self,
        client: EspUsbipBridgeClient,
        port: str,
        *,
        force: bool = False,
        poll_s: float = 0.5,
    ) -> None:
        self.client = client
        self.port = port
        self.force = force
        self.poll_s = poll_s

    @property
    def label(self) -> str:
        return f"bridge port {self.port}" + (" (force)" if self.force else "")

    def _explain(self, exc: EspBridgeNotSwitchableError, action: str) -> EspBridgeError:
        return EspBridgeNotSwitchableError(
            f"bridge refused power {action} on port {self.port} (409: "
            f"{exc.error or exc}); the hub is not per-port switched or the port feeds "
            "another hub. Use a per-port switched hub, or set power_control: "
            "bridge-port:force only if this hub really switches the port.",
            status=exc.status,
            error=exc.error,
        )

    async def on(self) -> None:
        try:
            await self.client.port_on(self.port, force=self.force)
        except EspBridgeNotSwitchableError as exc:
            raise self._explain(exc, "on") from exc

    async def off(self) -> None:
        try:
            await self.client.port_off(self.port, force=self.force)
        except EspBridgeNotSwitchableError as exc:
            raise self._explain(exc, "off") from exc

    async def present(self) -> bool:
        """Presence of the DUT on the bridge; an unreachable bridge reads as absent."""
        try:
            return await self.client.device_present(self.port)
        except EspBridgeError as exc:
            log.debug("bridge presence probe for %s failed: %s", self.port, exc)
            return False

    async def present_checked(self) -> bool:
        """Presence for power-off verification: an unreachable bridge RAISES.

        :func:`~hil_controller.adapters.power_verify.await_absent` counts a
        raise as "still present", so a bridge that stops answering is never
        taken as proof that the DUT lost power (``present`` would say absent).
        """
        return bool(await self.client.device_present(self.port))

    async def await_presence(self, present: bool, *, timeout_s: float) -> bool:
        """Poll for an observed presence state; transport errors are not absence."""
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                if await self.client.device_present(self.port) == present:
                    return True
            except EspBridgeError as exc:
                log.debug("bridge presence observation for %s failed: %s", self.port, exc)
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(self.poll_s)

    async def _await_cycle_state(self, on: bool, *, timeout_s: float) -> bool:
        """Require actual hub power and device presence to agree with the request.

        Desired/pending/mismatch are optional on older bridge firmware. Actual
        power is required: an accepted POST or a missing device alone cannot
        establish a successful power transition.
        """
        deadline = time.monotonic() + timeout_s
        expected = "on" if on else "off"
        while True:
            try:
                found = find_hub_port(await self.client.hubs(), self.port)
                if found is not None:
                    _, port = found
                    matches = (
                        port.get("power") == expected
                        and port.get("desired", expected) == expected
                        and not port.get("pending")
                        and not port.get("mismatch", False)
                        and port.get("user_off", not on) == (not on)
                        and (not on or port.get("enabled") is True)
                    )
                    if matches and await self.client.device_present(self.port) == on:
                        return True
            except EspBridgeError as exc:
                log.debug("bridge power observation for %s failed: %s", self.port, exc)
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(self.poll_s)

    async def power_cycle(
        self,
        *,
        off_s: float = 1.0,
        settle_s: float = 2.0,
        disappear_timeout_s: float = 10.0,
        reappear_timeout_s: float = 30.0,
        on_line: Callable[[str], None] | None = None,
        require_power_drop: bool = False,
        device: str | None = None,
    ) -> bool:
        """Detection-driven cold boot: off → await gone → (off_s) → on → await back.

        Mirrors the solenoid ``power_cycle`` stage's defaults (off 1 s, disappear
        ≤10 s, reappear ≤30 s, settle 2 s). Returns True only after verified
        off/absent and on/present states. Always requests power-on after an
        off-state observation timeout, but does not report that as a cold boot.

        With ``require_power_drop`` a DUT that was present before the OFF and is
        still enumerated after ``disappear_timeout_s`` raises
        :class:`~hil_controller.adapters.power_verify.PowerOffIneffectiveError`
        (after power-on is requested): the OFF had no effect. An unverified off
        state with the DUT gone (e.g. no power read-back) still just returns
        False.
        """

        def _say(msg: str) -> None:
            if on_line is not None:
                on_line(msg)

        was_present = await self.client.device_present(self.port)
        _say(f"power-cycle {self.label}: device {'present' if was_present else 'absent'} pre-cycle")
        started = time.monotonic()
        await self.off()
        off_verified = await self._await_cycle_state(False, timeout_s=disappear_timeout_s)
        if off_verified:
            _say(f"device disappeared and port power is off (within {disappear_timeout_s:.0f}s)")
        elif (
            was_present
            and require_power_drop
            # One absent sample is not "gone": a blipping or boot-looping board
            # must stay off the bus for the confirm window. (A bridge that stops
            # answering reads as absent here: with no read-back either, the
            # cycle is reported unverified, not as an ineffective OFF.)
            and not await await_absent(
                self.present,
                timeout_s=0,
                poll_s=self.poll_s,
                confirm_s=ABSENT_CONFIRM_S,
            )
        ):
            await self.on()  # back to the known-ON state
            err = PowerOffIneffectiveError(
                device=device or f"the DUT at {self.port}",
                backend=self.label,
                timeout_s=disappear_timeout_s,
            )
            _say(f"ERROR: {err}")
            raise err
        else:
            _say(
                f"WARNING: power-off/absence not verified within {disappear_timeout_s:.0f}s; "
                "restoring power-on, but this cycle cannot pass"
            )
        remaining_off = off_s - (time.monotonic() - started)
        if remaining_off > 0:
            await asyncio.sleep(remaining_off)
        await self.on()
        if await self._await_cycle_state(True, timeout_s=reappear_timeout_s):
            _say(f"device re-enumerated after power-on (within {reappear_timeout_s:.0f}s)")
            if settle_s > 0:
                await asyncio.sleep(settle_s)
            return off_verified
        _say(
            f"WARNING: device did not re-enumerate with verified port power "
            f"within {reappear_timeout_s:.0f}s of power-on"
        )
        return False
