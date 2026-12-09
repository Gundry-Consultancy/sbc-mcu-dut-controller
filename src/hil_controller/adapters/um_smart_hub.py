"""Unexpected Maker "Smart USB Hub" per-port power (``power_control: um-hub``).

The hub is a 7-port USB hub run by an ESP32-S3. Its downstream USB port 1 is
the S3 controller itself; USB ports 2..7 are the six DUT ports, which the hub's
HTTP API numbers ``n = 1..6`` (``n = USB port - 1``). Each DUT port's VBUS is
switched by the firmware (a TPS2552 per port) and read back through two
INA3221 monitors, so unlike a ganged hub (where ``uhubctl`` only detaches the
port logically) this is real power control **with state read-back**.

API used (firmware 2.3.0, ``UnexpectedMaker/um_smart_usb_hub_6``
``docs/rest_api.md`` and ``firmware/src/web/HubWebServer.cpp``):

- ``GET  /api/hub``          whole-hub snapshot (fw, uptime, reset reason,
                             ``s3_usb_connected``, power rails)
- ``GET  /api/ports``        all six ports: ``enabled``, ``occupied``,
                             ``fault``, ``state``, ``volts``, ``ma``, ``mw``
- ``GET  /api/ports/{n}``    one port, plus its start-up ``power_mode``
                             (``manual`` | ``boot`` | ``connect``)
- ``POST /api/port?n=&on=``  switch one port; the reply is ``/api/status``
                             read back *after* applying

Everything else the hub offers is deliberately unreachable from this client
(:data:`ALLOWED_GET_PATHS`, :data:`ALLOWED_POST_PATHS`): the all-port switch
``/api/hub/ports`` (never bulk-OFF), the controller's own USB connection
``/api/hub/usbs3`` / ``/api/usbs3``, ``/api/hub/reboot``, and the persistent
``/api/settings`` / ``/api/schedules`` writes (the start-up ``power_mode`` is an
operator decision; the controller only reads it).

Safety rules enforced here, before any request is sent:

- ``n`` must be 1..6. ``n = 0`` / USB port 1 is the hub's own ESP32-S3
  controller and is rejected (:class:`UmHubForbiddenPortError`): resetting or
  depowering it drops all six DUT ports at once.
- When the device's ``hub_port_path`` is known its last segment must be
  ``n + 1``; this also rejects the hub's built-in ports (.8 LAN, .9 card
  reader, .10 CH347), which have no API port.
- Where the device is configured (topology seed, PATCH, web form) the whole
  path must be the hub's own USB path plus ``.{n + 1}``. The hub's path is
  declared once, on the host, in its power-up cascade step
  (``power_up.after_channels: [{type: um-hub, url, usb_path}]``), and no two
  devices may claim the same ``{url, port}``.
- ``POST /api/port`` answers 200 and switches nothing for a malformed query,
  so a switch only counts as done when the read-back ``enabled`` matches the
  request; otherwise :class:`UmHubError` is raised and no state change is
  claimed. An ON also needs the hub's ``main5v`` and ``upstream5v`` rails
  (same reply): ``enabled`` with main 5 V absent is a dead port (LED pink).

Every switch is logged (``log.warning``) and handed to an optional async
``audit`` callable (see :func:`db_audit`), success or failure.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any

import httpx

log = logging.getLogger(__name__)

#: ``devices.power_control`` value selecting this backend.
POWER_CONTROL_UM_HUB = "um-hub"

#: API port numbers of the six DUT ports (USB ports 2..7).
DUT_PORTS = range(1, 7)
#: The hub's own ESP32-S3 controller: USB downstream port 1 (``n = 0``).
CONTROLLER_USB_PORT = 1

DEFAULT_TIMEOUT_S = 5.0

ALLOWED_GET_PATHS = re.compile(r"^/api/(hub|ports|ports/[1-6])$")
ALLOWED_POST_PATHS = frozenset({"/api/port"})

#: Audit-log event written for every switch attempt.
AUDIT_EVENT = "power.um_hub.switch"

#: ``power_up.after_channels`` step type of the host cascade's Smart USB Hub
#: step (registered by :func:`register_um_hub_power_up_hook`). Its config also
#: declares the hub: ``{type: um-hub, url: http://<hub>, usb_path: 1-1.1.1}``.
POWER_UP_STEP = "um-hub"

#: Port LED states meaning "enabled but no main 5 V" (fw ``rest_api.md``).
NO_MAIN_5V_STATES = frozenset({"pink", "pinkpulse"})

AuditFn = Callable[[dict[str, Any]], Awaitable[None]]


class UmHubError(RuntimeError):
    """A hub API call failed: transport error, non-2xx, bad body or read-back mismatch."""


class UmHubForbiddenPortError(UmHubError, ValueError):
    """The request would touch the hub's controller port or a non-API port."""


# --------------------------------------------------------------------------- #
# configuration / validation                                                  #
# --------------------------------------------------------------------------- #


def hub_base_url(url: str) -> str:
    """``http://<host>`` for a bare host, the URL itself otherwise (no trailing /)."""
    value = (url or "").strip()
    if not value:
        raise ValueError("power_hub.url is required (e.g. http://192.168.1.108)")
    if "://" not in value:
        value = f"http://{value}"
    if not value.startswith(("http://", "https://")):
        raise ValueError(f"power_hub.url must be http(s): {url!r}")
    return value.rstrip("/")


def check_port(n: Any) -> int:
    """Return API port ``n`` as an int, or raise for anything but 1..6."""
    try:
        port = int(n)
    except (TypeError, ValueError):
        raise UmHubForbiddenPortError(f"um-hub port must be an integer 1..6, got {n!r}") from None
    if port == CONTROLLER_USB_PORT - 1:
        raise UmHubForbiddenPortError(
            "um-hub port 0 (USB port 1) is the hub's own ESP32-S3 controller; it is never "
            "switched or reset (that would drop every DUT port on the hub)"
        )
    if port not in DUT_PORTS:
        raise UmHubForbiddenPortError(f"um-hub port must be 1..6 (USB ports 2..7), got {port}")
    return port


def check_hub_port_path(n: int, hub_port_path: str | None) -> None:
    """``hub_port_path`` (``1-1.1.1.4``) must be USB port ``n + 1`` of the hub."""
    path = (hub_port_path or "").strip()
    if not path:
        return
    last = path.rsplit(".", 1)[-1] if "." in path else ""
    if last == str(CONTROLLER_USB_PORT):
        raise UmHubForbiddenPortError(
            f"hub_port_path {path} is USB port 1 of the Smart USB Hub: its own ESP32-S3 "
            "controller, which is never switched or reset"
        )
    if last != str(n + 1):
        raise UmHubForbiddenPortError(
            f"hub_port_path {path} does not match um-hub port {n} (API n = USB port - 1, "
            f"so port {n} is USB port {n + 1}, path ending .{n + 1})"
        )


def check_hub_parent(n: int, hub_port_path: str | None, hub_usb_path: str) -> None:
    """``hub_port_path`` must be exactly the hub's ``usb_path`` + ``.{n + 1}``.

    The last segment alone proves nothing (``1-1.4`` on another hub also ends
    ``.4``); with the full path a device on a different hub can never be bound
    to this hub's port and switch another board's power.
    """
    path = (hub_port_path or "").strip()
    want = f"{hub_usb_path.strip()}.{n + 1}"
    if not path:
        raise ValueError(
            f"power_control um-hub needs hub_port_path (expected {want} for port {n})"
        )
    if path != want:
        raise UmHubForbiddenPortError(
            f"hub_port_path {path} is not USB port {n + 1} of the Smart USB Hub at "
            f"{hub_usb_path} (expected {want}; API n = USB port - 1)"
        )


def check_protected_paths(hub_port_path: str | None, protected: Iterable[str]) -> None:
    """Refuse a device whose ``hub_port_path`` is a host-protected USB path
    (exact busid or the same port chain, as everywhere else: ``usb_protection``)."""
    from hil_controller.usb_protection import protected_hit

    path = (hub_port_path or "").strip()
    hit = protected_hit(path, [str(p).strip() for p in protected]) if path else None
    if hit:
        raise UmHubForbiddenPortError(
            f"hub_port_path {path} is a protected USB path on this host ({hit}; never switched)"
        )


def hub_usb_paths(power_up: Any) -> dict[str, str]:
    """``{hub base url: hub usb_path}`` declared by a host's ``power_up``.

    Read from its ``after_channels`` steps of type :data:`POWER_UP_STEP`
    (``{type: um-hub, url, usb_path}``). *power_up* may be the topology mapping
    or the DB's ``power_up_json`` string. Steps without both keys are skipped.
    """
    if isinstance(power_up, str):
        try:
            power_up = json.loads(power_up)
        except ValueError:
            return {}
    if not isinstance(power_up, dict):
        return {}
    out: dict[str, str] = {}
    for step in power_up.get("after_channels") or []:
        if not isinstance(step, dict) or str(step.get("type") or "") != POWER_UP_STEP:
            continue
        url, usb_path = step.get("url"), str(step.get("usb_path") or "").strip()
        if not url or not usb_path:
            continue
        try:
            out[hub_base_url(str(url))] = usb_path
        except ValueError:
            continue
    return out


def check_hub_declared(url: str, hub_paths: dict[str, str]) -> str:
    """The declared ``usb_path`` of the hub at *url*, or raise."""
    base = hub_base_url(url)
    if base not in hub_paths:
        raise ValueError(
            f"Smart USB Hub {base} is not declared on this device's USB host: add "
            f"{{type: {POWER_UP_STEP}, url: {base}, usb_path: <the hub's USB path>}} to "
            "the host's power_up.after_channels"
        )
    return hub_paths[base]


async def um_hub_port_claimant(
    db: Any, url: str, port: int, *, exclude_id: str | None = None
) -> str | None:
    """The id of another device already powered from ``{url, port}``, else None."""
    base = hub_base_url(url)
    async with db.execute(
        "SELECT id, power_hub_json FROM devices WHERE LOWER(COALESCE(power_control, '')) = ?",
        (POWER_CONTROL_UM_HUB,),
    ) as cur:
        rows = [dict(r) for r in await cur.fetchall()]
    for r in rows:
        if exclude_id is not None and r["id"] == exclude_id:
            continue
        hub = device_power_hub(r)
        if not hub:
            continue
        try:
            same_url = hub_base_url(str(hub.get("url") or hub.get("host") or "")) == base
            if same_url and int(str(hub.get("port"))) == int(port):
                return str(r["id"])
        except (TypeError, ValueError):
            continue
    return None


def normalize_power_hub(
    value: Any,
    *,
    hub_port_path: str | None = None,
    protected_paths: Iterable[str] = (),
    hub_paths: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Validate a ``power_hub`` mapping and return ``{"url": ..., "port": n}``.

    Accepts ``{"url": ..., "port": n}`` (``host`` is an alias of ``url``).
    With ``hub_paths`` (:func:`hub_usb_paths` of the device's USB host; every
    configuration path passes it) the hub must be declared there and
    ``hub_port_path`` must be its ``usb_path`` + ``.{n + 1}``.
    Raises :class:`ValueError` (or its subclass
    :class:`UmHubForbiddenPortError`) with an operator-readable message.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise ValueError("power_hub must be a mapping {url, port}") from None
    if not isinstance(value, dict):
        raise ValueError("power_hub must be a mapping {url, port}")
    unknown = sorted(set(value) - {"url", "host", "port"})
    if unknown:
        raise ValueError(f"power_hub: unknown key(s) {unknown}; expected url and port")
    url = hub_base_url(str(value.get("url") or value.get("host") or ""))
    if value.get("port") is None:
        raise ValueError("power_hub.port is required (API port 1..6 = USB port 2..7)")
    port = check_port(value.get("port"))
    check_hub_port_path(port, hub_port_path)
    if hub_paths is not None:
        check_hub_parent(port, hub_port_path, check_hub_declared(url, hub_paths))
    check_protected_paths(hub_port_path, protected_paths)
    return {"url": url, "port": port}


def validate_device_power(
    power_control: str | None,
    power_hub: Any,
    *,
    hub_port_path: str | None = None,
    protected_paths: Iterable[str] = (),
    hub_paths: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Cross-field check of a device's merged power fields.

    ``power_control: um-hub`` needs a valid ``power_hub``; any other
    ``power_control`` must not carry one. Returns the normalized ``power_hub``
    (None when the device is not um-hub powered).
    """
    pc = (power_control or "").strip().lower()
    has_hub = power_hub not in (None, "", {}, "null")
    if pc == POWER_CONTROL_UM_HUB:
        if not has_hub:
            raise ValueError("power_control um-hub needs power_hub: {url, port}")
        return normalize_power_hub(
            power_hub,
            hub_port_path=hub_port_path,
            protected_paths=protected_paths,
            hub_paths=hub_paths,
        )
    if has_hub:
        raise ValueError("power_hub is only used with power_control: um-hub")
    return None


async def host_power_context(
    db_path: str, host_id: str | None
) -> tuple[list[str], dict[str, str]]:
    """``(protected_usb_paths, hub_usb_paths)`` of *host_id* from the DB, for
    validating a device's ``power_hub`` (both empty for an unknown host)."""
    from hil_controller.usb_protection import host_protected_usb_paths

    protected = await host_protected_usb_paths(db_path, host_id)
    paths: dict[str, str] = {}
    if db_path and host_id:
        from hil_controller.db.connection import get_db

        try:
            async with get_db(db_path) as db:
                cur = await db.execute("SELECT power_up_json FROM hosts WHERE id=?", (host_id,))
                row = await cur.fetchone()
        except Exception:  # noqa: BLE001 — an old DB without the column
            row = None
        if row is not None:
            paths = hub_usb_paths(row["power_up_json"])
    return protected, paths


def device_power_hub(device: dict[str, Any]) -> dict[str, Any] | None:
    """The device's raw ``power_hub`` mapping: the DB's ``power_hub_json`` (the
    live, authoritative value) when present, else a topology ``power_hub`` dict."""
    raw = device.get("power_hub_json")
    value: Any = None
    if raw:
        try:
            value = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            value = None
    if value in (None, "", {}):
        value = device.get("power_hub")
    return value if isinstance(value, dict) else None


def uses_um_hub_power(device: dict[str, Any]) -> bool:
    """True when the device selects ``power_control: um-hub`` (config not yet validated)."""
    return str(device.get("power_control") or "").strip().lower() == POWER_CONTROL_UM_HUB


# --------------------------------------------------------------------------- #
# HTTP client                                                                 #
# --------------------------------------------------------------------------- #


def _norm_port(entry: dict[str, Any]) -> dict[str, Any]:
    """One port entry in the ``/api/ports`` field names (``/api/status`` uses v/mon)."""
    out = dict(entry)
    if "v" in out and "volts" not in out:
        out["volts"] = out.pop("v")
    if "mon" in out and "monitor" not in out:
        out["monitor"] = out.pop("mon")
    return out


def rails_problem(body: Any) -> str | None:
    """Why the hub's ports are not actually powered, else None.

    Reads ``main5v`` / ``upstream5v`` (``/api/status``, the ``POST /api/port``
    reply) or ``power.main_5v`` / ``power.upstream_5v`` (``/api/hub``). A
    missing field counts as absent: only a reported ``true`` proves power.
    """
    if not isinstance(body, dict):
        return "no hub status"
    raw = body.get("power")
    power: dict[str, Any] = raw if isinstance(raw, dict) else {}
    main = body.get("main5v", power.get("main_5v"))
    upstream = body.get("upstream5v", power.get("upstream_5v"))
    missing = [
        name for name, value in (("main 5V", main), ("upstream 5V", upstream))
        if value is not True
    ]
    if missing:
        return f"hub reports {' and '.join(missing)} absent"
    return None


def _find_port(body: Any, n: int) -> dict[str, Any] | None:
    ports = body.get("ports") if isinstance(body, dict) else None
    if not isinstance(ports, list):
        return None
    for entry in ports:
        if isinstance(entry, dict) and entry.get("n") == n:
            return _norm_port(entry)
    return None


def _make_http_client(timeout_s: float) -> httpx.AsyncClient:
    """The HTTP client used when none is injected (tests patch this)."""
    return httpx.AsyncClient(timeout=timeout_s)


class UmSmartHubClient:
    """Minimal, allow-listed async client for one hub's HTTP API."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = hub_base_url(base_url)
        self._timeout = timeout_s
        self._client = client  # injectable for tests (httpx.MockTransport)

    async def _request(
        self, method: str, path: str, *, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if method == "GET":
            if not ALLOWED_GET_PATHS.match(path):
                raise UmHubForbiddenPortError(f"um-hub client refuses GET {path}")
        elif method == "POST":
            if path not in ALLOWED_POST_PATHS:
                raise UmHubForbiddenPortError(f"um-hub client refuses POST {path}")
        else:
            raise UmHubForbiddenPortError(f"um-hub client refuses {method} {path}")
        url = self.base_url + path
        try:
            if self._client is not None:
                resp = await self._client.request(
                    method, url, params=params, timeout=self._timeout
                )
            else:
                async with _make_http_client(self._timeout) as client:
                    resp = await client.request(method, url, params=params)
        except httpx.HTTPError as exc:
            raise UmHubError(f"{method} {url} failed: {type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            raise UmHubError(f"{method} {url} -> HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            body = resp.json()
        except ValueError:
            raise UmHubError(f"{method} {url}: response is not JSON") from None
        if not isinstance(body, dict):
            raise UmHubError(f"{method} {url}: response is not a JSON object")
        return body

    async def hub(self) -> dict[str, Any]:
        """``GET /api/hub``."""
        return await self._request("GET", "/api/hub")

    async def ports(self) -> list[dict[str, Any]]:
        """``GET /api/ports``: the six port entries in port order."""
        body = await self._request("GET", "/api/ports")
        ports = body.get("ports")
        if not isinstance(ports, list):
            raise UmHubError(f"GET {self.base_url}/api/ports: no ports list")
        return [_norm_port(p) for p in ports if isinstance(p, dict)]

    async def port(self, n: int) -> dict[str, Any]:
        """``GET /api/ports/{n}``: one port with its start-up ``power_mode``."""
        n = check_port(n)
        return _norm_port(await self._request("GET", f"/api/ports/{n}"))

    async def set_port(self, n: int, on: bool) -> dict[str, Any]:
        """``POST /api/port?n=&on=`` and verify the read-back; returns the port entry."""
        n = check_port(n)
        body = await self._request("POST", "/api/port", params={"n": n, "on": 1 if on else 0})
        entry = _find_port(body, n)
        if entry is None:
            raise UmHubError(
                f"POST {self.base_url}/api/port n={n}: no read-back for port {n} in the reply"
            )
        if bool(entry.get("enabled")) != bool(on):
            raise UmHubError(
                f"POST {self.base_url}/api/port n={n} on={int(on)}: read-back says "
                f"enabled={entry.get('enabled')} (the hub did not apply the switch)"
            )
        if on:
            # enabled is the switch, not power: the reply's rails must be up too.
            problem = rails_problem(body)
            if problem is None and str(entry.get("state") or "") in NO_MAIN_5V_STATES:
                problem = f"port LED state {entry.get('state')} (no main 5V)"
            if problem:
                raise UmHubError(
                    f"POST {self.base_url}/api/port n={n} on=1: port enabled but not "
                    f"powered: {problem} (infra error, not a test verdict)"
                )
        return entry


# --------------------------------------------------------------------------- #
# audit                                                                       #
# --------------------------------------------------------------------------- #


def db_audit(db_path: str) -> AuditFn | None:
    """An ``audit`` callable writing :data:`AUDIT_EVENT` rows to ``audit_log``."""
    if not db_path:
        return None

    async def _audit(record: dict[str, Any]) -> None:
        from hil_controller.db.connection import audit_event, get_db

        try:
            async with get_db(db_path) as db:
                await audit_event(
                    db,
                    AUDIT_EVENT,
                    subject=str(record.get("source") or ""),
                    entity_id=str(record.get("device_id") or ""),
                    detail=record,
                )
        except Exception:  # noqa: BLE001 — auditing must never break a power action
            log.warning("um-hub audit write failed", exc_info=True)

    return _audit


# --------------------------------------------------------------------------- #
# one DUT port                                                                #
# --------------------------------------------------------------------------- #


def _summary(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    if entry is None:
        return None
    return {
        k: entry.get(k)
        for k in ("enabled", "occupied", "fault", "state", "volts", "ma")
        if k in entry
    }


def describe_port(entry: dict[str, Any] | None) -> str:
    """``enabled, occupied, 4.86 V / 50.0 mA`` for log lines and probe reasons."""
    if entry is None:
        return "port state unknown"
    parts = ["on" if entry.get("enabled") else "off"]
    parts.append("occupied" if entry.get("occupied") else "nothing plugged in")
    if entry.get("fault"):
        parts.append("OVER-CURRENT FAULT")
    if entry.get("monitor", True) and entry.get("volts") is not None:
        volts = float(entry.get("volts") or 0)
        parts.append(f"{volts:.2f} V / {float(entry.get('ma') or 0):.1f} mA")
    return ", ".join(parts)


class UmHubPortPower:
    """Power one DUT through its Smart USB Hub port, with read-back.

    Duck-types the parts of
    :class:`~hil_controller.adapters.esp_usbip_bridge.BridgePortPower` the
    stages use (``label``, ``on``, ``off``) and adds ``read`` / ``is_on`` for
    state-restoring callers.
    """

    def __init__(
        self,
        client: UmSmartHubClient,
        n: int,
        *,
        device_id: str = "",
        source: str = "",
        audit: AuditFn | None = None,
        on_line: Callable[[str], None] | None = None,
    ) -> None:
        self.client = client
        self.n = check_port(n)
        self.device_id = device_id
        self.source = source
        self.audit = audit
        self.on_line = on_line

    @property
    def port(self) -> str:
        return str(self.n)

    @property
    def label(self) -> str:
        return f"um-hub {self.client.base_url} port {self.n} (USB port {self.n + 1})"

    def _say(self, msg: str) -> None:
        if self.on_line is not None:
            self.on_line(msg)

    async def read(self) -> dict[str, Any]:
        """The port's live state (``GET /api/ports/{n}``, includes ``power_mode``)."""
        return await self.client.port(self.n)

    async def is_on(self) -> bool | None:
        """Observed port power: True/False, or None when the hub can't be read."""
        try:
            return bool((await self.read()).get("enabled"))
        except UmHubError as exc:
            log.warning("%s: state read failed: %s", self.label, exc)
            return None

    async def switch(self, on: bool) -> dict[str, Any]:
        """Switch the port and verify; audits and logs the attempt either way."""
        want = "on" if on else "off"
        before: dict[str, Any] | None = None
        try:
            before = await self.read()
        except UmHubError as exc:
            log.debug("%s: pre-switch read failed: %s", self.label, exc)
        record: dict[str, Any] = {
            "source": self.source,
            "device_id": self.device_id,
            "url": self.client.base_url,
            "n": self.n,
            "usb_port": self.n + 1,
            "requested": want,
            "before": _summary(before),
        }
        started = time.monotonic()
        try:
            after = await self.client.set_port(self.n, on)
        except UmHubError as exc:
            # The hub may have applied the switch and lost the reply (Wi-Fi):
            # record what the port really reads now, never an assumed state.
            actual: dict[str, Any] | None = None
            try:
                actual = await self.read()
            except UmHubError:
                pass
            record.update(ok=False, error=str(exc), after=_summary(actual))
            log.warning(
                "um-hub switch FAILED: %s %s (%s, device %s): %s",
                self.label, want, self.source, self.device_id, exc,
            )
            self._say(f"{self.label}: power {want} FAILED: {exc}")
            await self._audit(record)
            raise
        record.update(
            ok=True, error=None, after=_summary(after),
            elapsed_ms=round((time.monotonic() - started) * 1000),
        )
        log.warning(
            "um-hub switch: %s %s (%s, device %s): %s -> %s",
            self.label, want, self.source, self.device_id,
            describe_port(before), describe_port(after),
        )
        self._say(f"{self.label}: power {want} (read back: {describe_port(after)})")
        await self._audit(record)
        return after

    async def _audit(self, record: dict[str, Any]) -> None:
        if self.audit is None:
            return
        try:
            await self.audit(record)
        except Exception:  # noqa: BLE001 — never let auditing break the action
            log.warning("um-hub audit callback failed", exc_info=True)

    async def on(self) -> dict[str, Any]:
        return await self.switch(True)

    async def restore_on_after_failed_off(self) -> None:
        """After an ``off()`` that raised: if the port now reads OFF (the switch
        was applied but its reply lost), switch it back ON. Best effort, audited.
        Used by every cycle path so a failed cycle never leaves a DUT dark."""
        if await self.is_on() is False:
            try:
                await self.on()
            except UmHubError as exc:
                log.warning("%s: restore on after a failed off failed: %s", self.label, exc)

    async def off(self) -> dict[str, Any]:
        return await self.switch(False)

    async def power_cycle(
        self,
        *,
        off_s: float = 1.0,
        settle_s: float = 2.0,
        present: Callable[[], Awaitable[bool]] | None = None,
        disappear_timeout_s: float = 10.0,
        reappear_timeout_s: float = 30.0,
        poll_s: float = 0.5,
        require_power_drop: bool = False,
        device: str | None = None,
        absent_confirm_s: float = 4.0,
    ) -> bool:
        """Off -> (await gone) -> off_s -> on -> (await back) -> settle.

        ``present`` is the DUT's presence check on its USB host (the by-path
        node over SSH). Without it the cycle is timed only. The off read-back
        already proves the port's VBUS was switched. Returns True when the
        device was seen to go and come back (or no presence check was given).
        Power is always requested back on after a successful off.

        "Gone" means continuously absent for ``absent_confirm_s``, and still
        absent right before the power-on. With ``require_power_drop`` a DUT
        that was present and does not stay gone (VBUS off by read-back, yet the
        board stays up: back-powered, or the port mapping is wrong) raises
        :class:`~hil_controller.adapters.power_verify.PowerBackfeedSuspectedError`
        (``power_backfeed_suspected``, a ``PowerOffIneffectiveError``) after
        power is switched back on.
        """
        from hil_controller.adapters.power_verify import (
            PowerBackfeedSuspectedError,
            PowerOffIneffectiveError,
            await_absent,
            probe_presence,
            restore_after_ineffective,
            still_absent,
        )

        was_present = await probe_presence(present) if present is not None else None
        if present is not None:
            if was_present is None:
                self._say(
                    f"power-cycle {self.label}: presence check failed before the OFF; "
                    "the OFF cannot be verified"
                )
            elif was_present:
                self._say(f"power-cycle {self.label}: device present")
            else:
                self._say(
                    f"power-cycle {self.label}: device absent before the OFF; "
                    "the OFF cannot be verified"
                )
        started = time.monotonic()
        try:
            await self.off()
        except UmHubError:
            await self.restore_on_after_failed_off()
            raise
        gone_ok = True
        label = device or "the DUT"
        try:
            if present is not None and was_present:
                # The off read-back proved VBUS switched; a DUT that does not
                # stay gone is back-powered or on another port.
                gone_ok = await await_absent(
                    present,
                    timeout_s=disappear_timeout_s,
                    poll_s=poll_s,
                    confirm_s=absent_confirm_s,
                )
                self._say(
                    f"device disappeared after power-off (within {disappear_timeout_s:.0f}s)"
                    if gone_ok
                    else f"WARNING: device still present {disappear_timeout_s:.0f}s after "
                    "power-off (the hub read-back says the port is off)"
                )
                if not gone_ok and require_power_drop:
                    raise PowerBackfeedSuspectedError(
                        device=label, backend=self.label, timeout_s=disappear_timeout_s
                    )
            remaining = off_s - (time.monotonic() - started)
            if remaining > 0:
                await asyncio.sleep(remaining)
            if gone_ok and present is not None and was_present and not await still_absent(
                present
            ):
                gone_ok = False
                self._say(
                    "WARNING: device back on the bus before the power-on, with the port "
                    "still off by read-back"
                )
                if require_power_drop:
                    raise PowerBackfeedSuspectedError(
                        device=label, backend=self.label, timeout_s=disappear_timeout_s
                    )
        except PowerOffIneffectiveError as err:
            await restore_after_ineffective(self.on, err)  # back to the known-ON state
            raise
        except BaseException:
            await self.on()
            raise
        await self.on()
        back_ok = True
        if present is not None:
            back_ok = await _await(present, True, reappear_timeout_s, poll_s)
            self._say(
                f"device re-enumerated after power-on (within {reappear_timeout_s:.0f}s)"
                if back_ok
                else f"WARNING: device did not re-enumerate within {reappear_timeout_s:.0f}s "
                "of power-on"
            )
        if back_ok and settle_s > 0:
            await asyncio.sleep(settle_s)
        return gone_ok and back_ok


async def _await(
    present: Callable[[], Awaitable[bool]], want: bool, timeout_s: float, poll_s: float
) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if await present() == want:
                return True
        except Exception:  # noqa: BLE001 — a failed look is not an answer
            pass
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(poll_s)


def port_power_for_device(
    device: dict[str, Any],
    *,
    source: str,
    audit: AuditFn | None = None,
    on_line: Callable[[str], None] | None = None,
    client: httpx.AsyncClient | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> UmHubPortPower | None:
    """:class:`UmHubPortPower` for a ``power_control: um-hub`` device, else None.

    Re-validates the config at use time (port 1..6, ``hub_port_path`` = USB
    port n+1) and raises :class:`ValueError` / :class:`UmHubForbiddenPortError`
    for a bad one, so a hand-edited DB row can never reach the controller port.
    """
    if not uses_um_hub_power(device):
        return None
    cfg = normalize_power_hub(
        device_power_hub(device) or {}, hub_port_path=device.get("hub_port_path")
    )
    return UmHubPortPower(
        UmSmartHubClient(cfg["url"], client=client, timeout_s=timeout_s),
        cfg["port"],
        device_id=str(device.get("id") or ""),
        source=source,
        audit=audit,
        on_line=on_line,
    )


# --------------------------------------------------------------------------- #
# host-level: status + cascade power-up hook                                  #
# --------------------------------------------------------------------------- #


async def um_hub_ports_for_host(
    db_path: str, host_id: str, *, hub_paths: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """The host's um-hub DUT ports: ``[{device_id, url, port}]`` sorted by url, port.

    A device belongs to the host whose USB it is on (``hub_host_id``, else
    ``host_id``). Rows with an invalid ``power_hub`` are skipped with a warning.
    With ``hub_paths`` only hubs declared there are returned, and each device's
    ``hub_port_path`` must be that hub's ``usb_path`` + ``.{n + 1}``.
    """
    from hil_controller.db.connection import get_db

    async with get_db(db_path) as db:
        cur = await db.execute(
            "SELECT * FROM devices WHERE LOWER(COALESCE(power_control, '')) = ? "
            "AND COALESCE(NULLIF(hub_host_id, ''), host_id) = ? ORDER BY id",
            (POWER_CONTROL_UM_HUB, host_id),
        )
        rows = [dict(r) for r in await cur.fetchall()]
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            cfg = normalize_power_hub(
                device_power_hub(r) or {},
                hub_port_path=r.get("hub_port_path"),
                hub_paths=hub_paths,
            )
        except ValueError as exc:
            log.warning("um-hub: device %s skipped, bad power_hub: %s", r.get("id"), exc)
            continue
        out.append({"device_id": r["id"], **cfg})
    return sorted(out, key=lambda p: (p["url"], p["port"]))


async def um_hub_status(
    url: str,
    *,
    devices: Sequence[dict[str, Any]] = (),
    client: httpx.AsyncClient | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Read-only hub status: hub summary + every port with its ``power_mode``.

    ``devices`` (``[{device_id, port}]``) labels the ports. Never raises: a
    failed read is reported in ``error``.
    """
    hub = UmSmartHubClient(url, client=client, timeout_s=timeout_s)
    by_port = {int(d["port"]): d.get("device_id") for d in devices}
    out: dict[str, Any] = {"url": hub.base_url, "ok": False, "error": None, "ports": []}
    try:
        info = await hub.hub()
        out["hub"] = {
            k: info.get(k)
            for k in ("name", "fw", "uptime_s", "reset_reason", "s3_usb_connected", "power")
        }
        for n in DUT_PORTS:
            entry = await hub.port(n)
            out["ports"].append(
                {
                    "n": n,
                    "usb_port": n + 1,
                    "device_id": by_port.get(n),
                    **{
                        k: entry.get(k)
                        for k in (
                            "enabled", "occupied", "fault", "state", "name", "monitor",
                            "volts", "ma", "mw", "power_mode",
                        )
                    },
                }
            )
        out["ok"] = True
    except UmHubError as exc:
        out["error"] = str(exc)
    return out


async def um_hub_power_up(
    ports: Sequence[dict[str, Any]],
    *,
    passes: int = 2,
    settle_s: float = 2.0,
    source: str = "power-up",
    audit: AuditFn | None = None,
    on_line: Callable[[str], None] | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    """Cascade hook: turn the listed hub ports ON, in order, ``passes`` times.

    ``ports`` is :func:`um_hub_ports_for_host` output (or any ``[{url, port,
    device_id}]``), switched in the given order. Each pass reads every hub's
    ports once, then sends ``on=1`` only to ports that read **disabled**, so an
    already-on port is never touched. It never switches anything off and never
    uses the all-port endpoint. A port that cannot be read or switched, or a
    hub whose main / upstream 5 V is absent (``/api/hub``), is an error for the
    pass; ports are retried on the next pass. Returns one entry per
    pass: ``{"pass", "switched": [...], "errors": [...]}``.
    """
    results: list[dict[str, Any]] = []
    for p in range(1, max(1, int(passes)) + 1):
        switched: list[str] = []
        errors: list[str] = []
        states: dict[str, dict[int, bool]] = {}
        for entry in ports:
            url = hub_base_url(str(entry["url"]))
            if url in states:
                continue
            try:
                hub_client = UmSmartHubClient(url, client=client)
                states[url] = {
                    int(e["n"]): bool(e.get("enabled")) for e in await hub_client.ports()
                }
                # An enabled port is only powered with the hub's rails up; a
                # port already on but dead is an error, not "nothing to do".
                problem = rails_problem(await hub_client.hub())
                if problem:
                    errors.append(f"{url}: ports not powered: {problem}")
            except UmHubError as exc:
                errors.append(f"{url}: read failed: {exc}")
                log.warning("um-hub power-up pass %d: %s read failed: %s", p, url, exc)
        for entry in ports:
            url = hub_base_url(str(entry["url"]))
            n = check_port(entry["port"])
            if url not in states:
                continue  # unreadable this pass: never switch a port whose state is unknown
            if states[url].get(n):
                continue
            power = UmHubPortPower(
                UmSmartHubClient(url, client=client), n,
                device_id=str(entry.get("device_id") or ""), source=source,
                audit=audit, on_line=on_line,
            )
            try:
                await power.on()
                states[url][n] = True
                switched.append(f"{url}#{n}")
            except UmHubError as exc:
                errors.append(f"{url}#{n}: {exc}")
        results.append({"pass": p, "switched": switched, "errors": errors})
        log.warning(
            "um-hub power-up pass %d: switched on %s%s",
            p, switched or "nothing (all on)", f"; errors {errors}" if errors else "",
        )
        if settle_s > 0 and p < passes:
            await asyncio.sleep(settle_s)
    return results


async def um_hub_cascade_step(
    db_path: str,
    host_id: str,
    *,
    passes: int = 2,
    settle_s: float = 2.0,
    step: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The host power-up cascade's Smart USB Hub step (see :func:`make_um_hub_power_up_hook`).

    Runs once the host's solenoid channels (which feed the hub) are on: every
    ``um-hub`` device port of ``host_id`` is switched ON in hub/port order,
    ``passes`` times, only where it reads off (:func:`um_hub_power_up`).
    Audited as ``power.um_hub.switch`` with source ``power-up``. A host with no
    ``um-hub`` devices is a no-op. With a ``step`` (``{type: um-hub, url,
    usb_path}``) only that hub's ports are switched, and only devices whose
    ``hub_port_path`` is under its ``usb_path``.
    """
    hub_paths = hub_usb_paths({"after_channels": [step]}) if step else None
    if step is not None and not hub_paths:
        raise ValueError(
            f"power_up.after_channels {POWER_UP_STEP} step needs url and usb_path: {step}"
        )
    ports = await um_hub_ports_for_host(db_path, host_id, hub_paths=hub_paths)
    if hub_paths:
        ports = [p for p in ports if p["url"] in hub_paths]
    if not ports:
        return []
    return await um_hub_power_up(
        ports, passes=passes, settle_s=settle_s, source=f"power-up:{host_id}",
        audit=db_audit(db_path),
    )


def make_um_hub_power_up_hook(db_path: str) -> Callable[..., Awaitable[list[dict[str, Any]]]]:
    """The ``after_channels`` handler for ``{type: um-hub, url, usb_path}`` steps.

    :mod:`hil_controller.host_recovery` calls it as ``await hook(transport,
    step, host_id=..., pass_no=...)`` once per cascade pass; the cascade itself
    loops, so each call is one pass (``passes=1``, no settle of its own). Any
    read or switch error raises (:class:`UmHubError`), so the pass is recorded
    as failed and a power-up whose last pass failed is not ``ok``.
    """

    async def _hook(
        transport: Any, step: dict[str, Any], *, host_id: str | None, pass_no: int
    ) -> list[dict[str, Any]]:
        del transport  # the hub is driven over HTTP, not the host's shell
        if not host_id:
            raise UmHubError("um-hub power-up step needs the host id")
        results = await um_hub_cascade_step(
            db_path, host_id, passes=1, settle_s=0.0, step=step
        )
        errors = [e for r in results for e in r.get("errors") or []]
        if errors:
            raise UmHubError(f"um-hub power-up pass {pass_no}: {'; '.join(errors)}")
        return results

    return _hook


def register_um_hub_power_up_hook(db_path: str) -> None:
    """Register :func:`make_um_hub_power_up_hook` for :data:`POWER_UP_STEP` steps."""
    from hil_controller.host_recovery import register_power_up_hook

    register_power_up_hook(POWER_UP_STEP, make_um_hub_power_up_hook(db_path))

