"""In-memory fake of the Unexpected Maker Smart USB Hub HTTP API (fw 2.3.0).

Served through ``httpx.MockTransport``. Models what the controller relies on:

- ``GET /api/hub``, ``GET /api/ports``, ``GET /api/ports/{1..6}`` (with
  ``power_mode``), ``POST /api/port?n=&on=`` replying with the ``/api/status``
  body read back after applying (``v`` / ``mon`` field names);
- the firmware's leniency: a missing/bad ``n`` or ``on`` on ``/api/port``
  answers 200 and switches nothing (``stuck`` ports also ignore switches);
- every other hub endpoint exists too (all-port switch, S3 USB, reboot,
  settings), so a test can prove the controller never calls them;
- failure injection: ``fail_status`` (HTTP error) and ``timeout`` (transport
  timeout) for every request;
- the hub's power rails: ``main5v`` / ``upstream5v`` (reported in
  ``/api/status`` and ``/api/hub``); with main 5 V absent an enabled port's LED
  state is ``pink`` / ``pinkpulse`` and it reads 0 V, as on the real hub.

``calls`` records ``(method, path, params)`` for every request.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx

BASE_URL = "http://192.168.1.108"

#: Endpoints the controller must never touch.
FORBIDDEN = {
    ("POST", "/api/hub/ports"),
    ("POST", "/api/hub/usbs3"),
    ("POST", "/api/usbs3"),
    ("POST", "/api/hub/reboot"),
    ("POST", "/api/settings"),
    ("POST", "/api/schedules"),
}


class FakeUmHub:
    def __init__(
        self,
        *,
        enabled: dict[int, bool] | None = None,
        occupied: dict[int, bool] | None = None,
        power_mode: str = "boot",
        on_switch: Callable[[int, bool], None] | None = None,
    ) -> None:
        self.enabled = {n: True for n in range(1, 7)}
        self.enabled.update(enabled or {})
        self.occupied = {n: True for n in range(1, 7)}
        self.occupied.update(occupied or {})
        self.fault: dict[int, bool] = {n: False for n in range(1, 7)}
        self.power_mode = [power_mode] * 6
        self.stuck: set[int] = set()
        self.fail_status: int | None = None
        self.timeout = False
        #: POST /api/port applies the switch, then the reply is lost (timeout).
        self.timeout_after_apply = False
        self.s3_usb_connected = True
        self.main5v = True
        self.upstream5v = True
        self.uptime_s = 366
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self.on_switch = on_switch

    # ------------------------------------------------------------------ #
    def _port(self, n: int, *, status_names: bool = False, detail: bool = False) -> dict:
        on = self.enabled[n]
        volts = 4.86 if on and self.main5v else 0.0
        ma = 50.0 if on and self.main5v and self.occupied[n] else 0.0
        if self.fault[n]:
            state = "fault"
        elif on and not self.main5v:
            state = "pink" if self.occupied[n] else "pinkpulse"
        elif on:
            state = "green" if self.occupied[n] else "pulse"
        else:
            state = "blue" if self.occupied[n] else "off"
        out: dict[str, Any] = {
            "n": n,
            "enabled": on,
            "occupied": self.occupied[n],
            "fault": self.fault[n],
            "state": state,
            "name": "",
        }
        if status_names:
            out.update(mon=True, v=volts, ma=ma, mw=round(volts * ma, 1), sched=0)
        else:
            out.update(
                monitor=True, volts=volts, ma=ma, mw=round(volts * ma, 1),
                schedule={"count": 0, "next": None},
            )
        if detail:
            out["power_mode"] = self.power_mode[n - 1]
        return out

    def _status(self) -> dict:
        return {
            "name": "Smart USB Hub",
            "fw": "2.3.0",
            "rst": "POWERON",
            "uptime_s": self.uptime_s,
            "main5v": self.main5v,
            "upstream5v": self.upstream5v,
            "s3_usb_connected": self.s3_usb_connected,
            "ports": [self._port(n, status_names=True) for n in range(1, 7)],
        }

    def _hub(self) -> dict:
        return {
            "name": "Smart USB Hub",
            "fw": "2.3.0",
            "uptime_s": self.uptime_s,
            "reset_reason": "POWERON",
            "power": {"main_5v": self.main5v, "upstream_5v": self.upstream5v},
            "s3_usb_connected": self.s3_usb_connected,
            "ports_summary": {"count": 6, "powered": sum(self.enabled.values())},
        }

    def _switch(self, n: int, on: bool) -> None:
        if n not in self.enabled or n in self.stuck:
            return  # the firmware ignores it silently
        self.enabled[n] = on
        if self.on_switch is not None:
            self.on_switch(n, on)

    # ------------------------------------------------------------------ #
    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        self.calls.append((request.method, path, params))
        if self.timeout:
            raise httpx.ReadTimeout("timed out", request=request)
        if self.fail_status is not None:
            return httpx.Response(self.fail_status, text="internal error")
        if request.method == "GET":
            if path == "/api/hub":
                return httpx.Response(200, json=self._hub())
            if path == "/api/ports":
                return httpx.Response(200, json={"ports": [self._port(n) for n in range(1, 7)]})
            if path.startswith("/api/ports/"):
                tail = path.rsplit("/", 1)[-1]
                if tail.isdigit() and 1 <= int(tail) <= 6:
                    return httpx.Response(200, json=self._port(int(tail), detail=True))
                return httpx.Response(404, json={"error": "not found"})
            if path == "/api/status":
                return httpx.Response(200, json=self._status())
        if request.method == "POST":
            if path == "/api/port":
                if "n" in params and "on" in params:
                    try:
                        n, on = int(params["n"]), int(params["on"]) != 0
                    except ValueError:
                        n, on = 0, False
                    self._switch(n, on)
                if self.timeout_after_apply:
                    raise httpx.ReadTimeout("reply lost", request=request)
                return httpx.Response(200, json=self._status())
            if path == "/api/hub/ports":
                for n in range(1, 7):
                    self._switch(n, params.get("on") in ("1", "true", "on"))
                return httpx.Response(200, json={"ports": [self._port(n) for n in range(1, 7)]})
            if path in ("/api/hub/usbs3", "/api/usbs3"):
                self.s3_usb_connected = params.get("on") == "1"
                return httpx.Response(200, json=self._hub())
            if path in ("/api/hub/reboot", "/api/settings", "/api/schedules"):
                return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"error": "not found"})

    def http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    def install(self, monkeypatch: Any) -> None:
        """Route every controller-made hub request (no injected client) here."""
        from hil_controller.adapters import um_smart_hub

        monkeypatch.setattr(um_smart_hub, "_make_http_client", lambda _t: self.http_client())

    def posts(self) -> list[tuple[str, dict[str, str]]]:
        return [(p, q) for m, p, q in self.calls if m == "POST"]

    def forbidden_calls(self) -> list[tuple[str, str, dict[str, str]]]:
        return [c for c in self.calls if (c[0], c[1]) in FORBIDDEN]

    def dump(self) -> str:
        return json.dumps(self.calls)
