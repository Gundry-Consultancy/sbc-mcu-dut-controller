"""Host-level ``protected_usb_paths``: USB devices the controller never touches.

Some USB devices on a bench host are infrastructure, not DUTs. On rpi-hil003,
``1-1.1.1.1`` is the Unexpected Maker Smart USB Hub's own ESP32-S3 controller:
an esptool ``--after hard-reset`` on it (2026-12-09 survey) rebooted the hub
controller, and the hub came back with all six DUT ports off.

A host lists such busids in its topology record::

    protected_usb_paths: ["1-1.1.1.1"]

and no stage, route or recovery step may reset, flash, open or power-switch
them. This module holds the matching rules and the DB lookup; the enforcement
points are the device-record writes (seeder, ``PATCH /v1/devices``, the web
device form), the job gate (``RealHostRegistry.get_adapter``), the bench stage
runner (any stage port parameter), the power-up cascade's ``uhubctl`` steps and
the wedge-evidence peer list.

Matching is exact on the port chain. ``1-1.1.1.1`` must not match
``1-1.1.1.10`` (the hub's CH347), so there is no prefix or substring test. A
``/dev/serial/by-path/...-usb-0:1.1.1.1:1.0`` node is matched by its port
segment (the part between ``usb-0:`` and the next ``:``); by-path names carry no
bus number, so that comparison is on the chain after the ``<bus>-`` prefix.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any

log = logging.getLogger(__name__)

_BUSID_RE = re.compile(r"^(\d+)-(\d+(?:\.\d+)*)$")
_BYPATH_RE = re.compile(r"-usb-\d+:(\d+(?:\.\d+)*):")

#: Device-record fields that address a USB device on the host.
DEVICE_PATH_FIELDS = ("hub_port_path", "serial_port", "log_serial_port", "flash_serial_port")

#: Stage parameters that can point a stage at a USB device.
STAGE_PATH_KEYS = (
    "port",
    "serial_port",
    "flash_serial_port",
    "log_serial_port",
    "busid",
    "hub_port_path",
    "usb_path",
)


class ProtectedUsbPathError(RuntimeError):
    """Refused: the target is one of its host's ``protected_usb_paths``."""


def normalise_protected(raw: Any) -> list[str]:
    """Topology/DB value -> sorted unique busid strings (``[]`` when unset)."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        raw = [raw]
    out = {str(p).strip() for p in raw if str(p).strip()}
    return sorted(out)


def port_chain(value: Any) -> str | None:
    """The USB port chain (``1.1.1.1``) of a busid (``1-1.1.1.1``) or a
    by-path serial node (``...-usb-0:1.1.1.1:1.0``); None for anything else
    (``/dev/ttyACM0``, empty)."""
    if not value:
        return None
    text = str(value).strip()
    m = _BUSID_RE.match(text)
    if m:
        return m.group(2)
    m = _BYPATH_RE.search(text + ":") if "usb-" in text else None
    if m:
        return m.group(1)
    return None


def protected_hit(value: Any, protected: Iterable[str]) -> str | None:
    """The protected busid *value* addresses, or None.

    Exact match on the busid first; otherwise on the port chain (by-path nodes
    have no bus number). ``1-1.1.1.1`` never matches ``1-1.1.1.10``.
    """
    if not value:
        return None
    text = str(value).strip()
    chain = port_chain(text)
    for busid in protected:
        if text == busid:
            return busid
        if chain is not None and chain == port_chain(busid):
            return busid
    return None


def device_protected_hit(device: Mapping[str, Any], protected: Iterable[str]) -> str | None:
    """``"<field>=<value> (protected <busid>)"`` when a device record addresses a
    protected path, else None."""
    protected = list(protected)
    if not protected:
        return None
    for key in DEVICE_PATH_FIELDS:
        value = device.get(key)
        hit = protected_hit(value, protected)
        if hit:
            return f"{key}={value} (protected {hit})"
    return None


def stage_protected_hit(stage: Mapping[str, Any], protected: Iterable[str]) -> str | None:
    """Like :func:`device_protected_hit` for a stage's port parameters."""
    protected = list(protected)
    if not protected:
        return None
    for key in STAGE_PATH_KEYS:
        value = stage.get(key)
        hit = protected_hit(value, protected)
        if hit:
            return f"stage {key}={value} (protected {hit})"
    return None


def params_protected_hit(obj: Any, protected: Iterable[str], *, _depth: int = 0) -> str | None:
    """Walk a job request's ``params`` (stages, nested steps, port overrides) for
    any port-like key that addresses a protected path."""
    protected = list(protected)
    if not protected or _depth > 8:
        return None
    keys = set(STAGE_PATH_KEYS) | set(DEVICE_PATH_FIELDS)
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            if key in keys and isinstance(value, str):
                hit = protected_hit(value, protected)
                if hit:
                    return f"params {key}={value} (protected {hit})"
            if isinstance(value, (Mapping, list, tuple)):
                hit = params_protected_hit(value, protected, _depth=_depth + 1)
                if hit:
                    return hit
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            hit = params_protected_hit(item, protected, _depth=_depth + 1)
            if hit:
                return hit
    return None


def refusal(what: str, hit: str, host_id: str | None = None) -> str:
    where = f" on {host_id}" if host_id else ""
    return (
        f"{what} refused: {hit} is a protected USB path{where} (host protected_usb_paths). "
        "It is infrastructure (e.g. a smart hub's own controller), never a DUT: the "
        "controller never resets, flashes, opens or power-switches it"
    )


async def host_protected_usb_paths(db_path: str | None, host_id: str | None) -> list[str]:
    """The host's ``protected_usb_paths`` from the DB (``[]`` when unknown)."""
    if not db_path or not host_id:
        return []
    from hil_controller.db.connection import get_db

    try:
        async with get_db(db_path) as db:
            cur = await db.execute(
                "SELECT protected_usb_paths_json FROM hosts WHERE id=?", (host_id,)
            )
            row = await cur.fetchone()
    except Exception:  # noqa: BLE001 — an old DB without the column
        return []
    if row is None:
        return []
    return normalise_protected(json.loads(row["protected_usb_paths_json"] or "[]"))


async def device_record_refusal(
    db: Any, fields: Mapping[str, Any], *, current: Mapping[str, Any] | None = None
) -> str | None:
    """Why a device write (insert or patch) must be refused, or None.

    *fields* are the new values; *current* the existing row for a patch. The
    merged record's ``host_id`` / ``hub_host_id`` hosts are checked.
    """
    merged = {**(dict(current) if current else {}), **dict(fields)}
    hosts = {h for h in (merged.get("host_id"), merged.get("hub_host_id")) if h}
    for host_id in sorted(hosts):
        try:
            cur = await db.execute(
                "SELECT protected_usb_paths_json FROM hosts WHERE id=?", (host_id,)
            )
            row = await cur.fetchone()
        except Exception:  # noqa: BLE001 — an old DB without the column
            return None
        if row is None:
            continue
        protected = normalise_protected(json.loads(row["protected_usb_paths_json"] or "[]"))
        hit = device_protected_hit(merged, protected)
        if hit:
            return refusal(f"device {merged.get('id') or ''}".strip(), hit, host_id)
    return None
