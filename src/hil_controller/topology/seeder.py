"""Seed hosts, devices, auxes, and connections from topology.yaml into the DB."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite
import yaml

from hil_controller.adapters.board_identity import normalize_chip, normalize_mac
from hil_controller.usb_protection import device_protected_hit, normalise_protected

log = logging.getLogger(__name__)
_RUNTIME_PRESERVED_DEVICE_FIELDS = (
    "hub_host_id",
    "hub_port_path",
    "solenoid_channel",
    "usb_serial",
    "bootsel_channel",
    "bootsel_inverted",
    # Probed/assigned at runtime (e.g. a stable by-path set on the usbip page or
    # by a firmware-bench run); topology only fills it when the DB has none.
    "serial_port",
    # arduino-cli build target: set on the bench or seeded; topology fills blanks.
    "build_target",
    # Board identity (factory MAC + esptool chip family) recorded from a survey
    # or an identify; topology fills blanks, never overwrites a surveyed value.
    "mac",
    "chip",
    # WipperSnapper board id (verify_checkin); same rule as the identity above.
    "ws_board_id",
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _addr(value: Any) -> int | None:
    """Parse an I2C address from YAML: int, ``"0x59"`` hex string, or None."""
    if value is None:
        return None
    if isinstance(value, int):
        return value
    return int(str(value).strip(), 0)


def hub_feed_channels(host: dict[str, Any]) -> list[int]:
    """The host's ``hub_feed_channels`` as sorted unique ints (``[]`` when unset).

    A hub-feed channel powers a whole downstream hub (e.g. rpi-hil003 ch0 feeds
    the CH334 hub at 1-1.1.1), so the controller must never switch it.
    """
    raw = host.get("hub_feed_channels")
    if raw is None or raw == "":
        return []
    if isinstance(raw, (int, str)):
        raw = [raw]
    return sorted({int(str(ch).strip(), 0) for ch in raw})


def solenoid_timing_json(host: dict[str, Any]) -> str | None:
    """The host's ``solenoid_timing`` as JSON (None when unset or invalid).

    Only the keys given are stored (the rest keep their defaults), so the
    topology export round-trips. An invalid mapping is logged as a warning and
    ignored: the host then uses the default timings rather than failing start-up.
    """
    raw = host.get("solenoid_timing")
    if not raw:
        return None
    from hil_controller.adapters.solenoid_hub import SolenoidTiming

    try:
        if not isinstance(raw, dict):
            raise ValueError(f"expected a mapping, got {type(raw).__name__}")
        SolenoidTiming.from_mapping(raw)
    except (ValueError, TypeError) as exc:
        log.warning(
            "host %s: invalid solenoid_timing ignored, the host runs on the default "
            "solenoid timings (2 ON presses 3 s apart, 3 s wait, one 3.0 s OFF press): %s",
            host.get("id"),
            exc,
        )
        return None
    return json.dumps(raw, sort_keys=True)


def require_power_drop_value(device: dict[str, Any]) -> int | None:
    """Topology ``require_power_drop`` as the DB column: NULL (unset = true), 1 or 0."""
    raw = device.get("require_power_drop")
    if raw is None:
        return None
    return 1 if raw else 0


async def seed_topology(db_path: str, topology_file: str) -> None:
    if not topology_file:
        return
    path = Path(topology_file)
    if not path.exists():
        log.warning("Topology file not found: %s", path)
        return

    text = path.read_text()
    data = yaml.safe_load(text) or {}
    hosts = data.get("hosts", [])
    devices = data.get("devices", [])
    _restore_raw_macs(devices, text)
    auxes = data.get("auxes", [])
    cameras = data.get("cameras", [])
    connections = data.get("connections", [])
    peripherals = data.get("peripherals", [])
    strands = data.get("strands", [])

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys=OFF")

        for h in hosts:
            await db.execute(
                """
                INSERT INTO hosts
                    (id, role, addr, transport, ssh_user, ssh_key_path,
                     max_concurrent_jobs, capabilities_json, status, api_url, token_env,
                     hub_feed_channels_json, power_up_json, protected_usb_paths_json,
                     solenoid_timing_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    role=excluded.role, addr=excluded.addr,
                    transport=excluded.transport, ssh_user=excluded.ssh_user,
                    ssh_key_path=excluded.ssh_key_path,
                    max_concurrent_jobs=excluded.max_concurrent_jobs,
                    capabilities_json=excluded.capabilities_json,
                    api_url=excluded.api_url, token_env=excluded.token_env,
                    hub_feed_channels_json=excluded.hub_feed_channels_json,
                    power_up_json=excluded.power_up_json,
                    protected_usb_paths_json=excluded.protected_usb_paths_json,
                    solenoid_timing_json=excluded.solenoid_timing_json
                """,
                (
                    h["id"],
                    h.get("role", ""),
                    h.get("addr", ""),
                    h.get("transport", "ssh"),
                    h.get("ssh_user", "pi"),
                    h.get("ssh_key_path"),
                    h.get("max_concurrent_jobs"),
                    json.dumps(h.get("capabilities", [])),
                    h.get("status", "available"),
                    # esp-usbip-bridge hosts only (see hosts/esp_bridge.py).
                    h.get("api_url"),
                    h.get("token_env"),
                    json.dumps(hub_feed_channels(h)),
                    json.dumps(h["power_up"]) if h.get("power_up") else None,
                    json.dumps(normalise_protected(h.get("protected_usb_paths"))),
                    solenoid_timing_json(h),
                ),
            )

        for cam in cameras:
            await db.execute(
                """
                INSERT INTO cameras
                    (id, host_id, source, kind, model, resolution_w, resolution_h, fps,
                     pool, status, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    host_id=excluded.host_id, source=excluded.source,
                    kind=excluded.kind, model=excluded.model,
                    resolution_w=excluded.resolution_w, resolution_h=excluded.resolution_h,
                    fps=excluded.fps, pool=excluded.pool, notes=excluded.notes
                """,
                (
                    cam["id"],
                    cam.get("host_id"),
                    cam.get("source", ""),
                    cam.get("kind"),
                    cam.get("model", ""),
                    cam.get("resolution", [None, None])[0],
                    cam.get("resolution", [None, None])[1],
                    cam.get("fps"),
                    cam.get("pool", "public"),
                    cam.get("status", "available"),
                    cam.get("notes"),
                ),
            )

        protected_by_host = {
            h["id"]: normalise_protected(h.get("protected_usb_paths")) for h in hosts
        }
        # um-hub: each host declares its Smart USB Hubs (url + USB path) once,
        # in power_up.after_channels; every DUT port is validated against it.
        hub_ctx = _HubContext(db, hosts, protected_by_host)
        refused: set[str] = set()
        for d in devices:
            # A device record pointed at a host's protected USB path (e.g. the
            # Maker hub's own controller, 1-1.1.1.1) is never seeded: a job on it
            # would reset the hub. Logged and skipped, never a startup crash.
            hit = None
            for hid in (d.get("host_id"), d.get("hub_host_id")):
                hit = hit or device_protected_hit(d, protected_by_host.get(hid, []))
            if hit:
                log.error(
                    "topology: device %s NOT seeded: %s is a protected USB path of its host",
                    d.get("id"), hit,
                )
                refused.add(str(d.get("id")))
                continue
            existing = await _existing_device_row(db, d["id"])
            runtime_values = _merge_runtime_device_fields(existing, d)
            await db.execute(
                """
                INSERT INTO devices
                    (id, host_id, kind, model, capabilities_json, usb_json,
                     pool, status, serial_port, flasher, camera_id, qr_identifier,
                     hub_host_id, hub_port_path, solenoid_channel, usb_serial,
                     bootsel_channel, bootsel_inverted, power_control, build_target,
                     force_power_probe, power_hub_json, mac, chip, require_power_drop,
                     ws_board_id, allow_shared_channel_probe)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    host_id=excluded.host_id, kind=excluded.kind,
                    model=excluded.model,
                    capabilities_json=excluded.capabilities_json,
                    usb_json=excluded.usb_json,
                    pool=excluded.pool,
                    serial_port=excluded.serial_port,
                    flasher=excluded.flasher,
                    camera_id=excluded.camera_id,
                    qr_identifier=excluded.qr_identifier,
                    hub_host_id=excluded.hub_host_id,
                    hub_port_path=excluded.hub_port_path,
                    solenoid_channel=excluded.solenoid_channel,
                    usb_serial=excluded.usb_serial,
                    bootsel_channel=excluded.bootsel_channel,
                    bootsel_inverted=excluded.bootsel_inverted,
                    power_control=excluded.power_control,
                    build_target=excluded.build_target,
                    force_power_probe=excluded.force_power_probe,
                    power_hub_json=excluded.power_hub_json,
                    mac=excluded.mac,
                    chip=excluded.chip,
                    require_power_drop=excluded.require_power_drop,
                    ws_board_id=excluded.ws_board_id,
                    allow_shared_channel_probe=excluded.allow_shared_channel_probe
                """,
                (
                    d["id"],
                    d["host_id"],
                    d.get("kind", ""),
                    d.get("model", ""),
                    json.dumps(d.get("capabilities", [])),
                    json.dumps(d["usb"]) if "usb" in d else None,
                    d.get("pool", "public"),
                    d.get("status", "available"),
                    runtime_values["serial_port"],
                    d.get("flasher"),
                    d.get("camera_id"),
                    d.get("qr_identifier"),
                    runtime_values["hub_host_id"],
                    runtime_values["hub_port_path"],
                    runtime_values["solenoid_channel"],
                    runtime_values["usb_serial"],
                    runtime_values["bootsel_channel"],
                    runtime_values["bootsel_inverted"],
                    d.get("power_control"),
                    runtime_values["build_target"],
                    1 if d.get("force_power_probe") else 0,
                    await hub_ctx.seed(d, runtime_values, existing),
                    runtime_values["mac"],
                    runtime_values["chip"],
                    require_power_drop_value(d),
                    runtime_values["ws_board_id"],
                    1 if d.get("allow_shared_channel_probe") else 0,
                ),
            )
            if existing:
                drift = _runtime_device_field_drift(existing, d, runtime_values)
                if drift:
                    log.warning(
                        "topology seed preserved runtime device fields for %s: %s",
                        d["id"],
                        ", ".join(sorted(drift)),
                    )
                    await db.execute(
                        "INSERT INTO audit_log (at, event, subject, repo, entity_id, detail_json) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            _now_iso(),
                            "topology.seed.device_drift",
                            "seeder",
                            "",
                            d["id"],
                            json.dumps(
                                {
                                    "topology_file": str(path),
                                    "fields": drift,
                                }
                            ),
                        ),
                    )
            await _seed_usb_ids(db, d)

        for a in auxes:
            await db.execute(
                """
                INSERT INTO auxes
                    (id, kind, model, capabilities_json, interface,
                     observability, pool, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    kind=excluded.kind, model=excluded.model,
                    capabilities_json=excluded.capabilities_json,
                    interface=excluded.interface,
                    observability=excluded.observability,
                    pool=excluded.pool
                """,
                (
                    a["id"],
                    a.get("kind", ""),
                    a.get("model", ""),
                    json.dumps(a.get("capabilities", [])),
                    a.get("interface", ""),
                    a.get("observability", "none"),
                    a.get("pool", "public"),
                    a.get("status", "available"),
                ),
            )

        for p in peripherals:
            await db.execute(
                """
                INSERT INTO peripherals
                    (id, kind, model, product_url, specs_json, notes)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    kind=excluded.kind, model=excluded.model,
                    product_url=excluded.product_url,
                    specs_json=excluded.specs_json,
                    notes=excluded.notes
                """,
                (
                    p["id"],
                    p.get("kind", "display"),
                    p.get("model", ""),
                    p.get("product_url"),
                    json.dumps(p["specs"]) if "specs" in p else None,
                    p.get("notes"),
                ),
            )

        # Seed device→peripheral associations from peripheral_ids on each device.
        for d in devices:
            if str(d.get("id")) in refused:
                continue
            for pid in d.get("peripheral_ids", []):
                await db.execute(
                    """
                    INSERT OR IGNORE INTO device_peripherals (device_id, peripheral_id)
                    VALUES (?, ?)
                    """,
                    (d["id"], pid),
                )

        # Seed I2C component strands + their components + per-DUT analog-mux routes.
        for s in strands:
            await db.execute(
                """
                INSERT INTO strands (id, mux_aux_id, mux_group, tca_address, pool, status, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    mux_aux_id=excluded.mux_aux_id, mux_group=excluded.mux_group,
                    tca_address=excluded.tca_address, pool=excluded.pool, notes=excluded.notes
                """,
                (
                    s["id"],
                    s.get("mux_aux"),
                    s.get("mux_group"),
                    _addr(s.get("tca_address")),
                    s.get("pool", "public"),
                    s.get("status", "available"),
                    s.get("notes"),
                ),
            )
            # Rebuild this strand's components each seed (declarative source of truth).
            await db.execute("DELETE FROM strand_components WHERE strand_id = ?", (s["id"],))
            for c in s.get("components", []):
                await db.execute(
                    """
                    INSERT INTO strand_components
                        (id, strand_id, model, address, tca_channel, ws_types_json,
                         capabilities_json, notes)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        c["id"],
                        s["id"],
                        c.get("model", ""),
                        _addr(c.get("address")),
                        c.get("tca_channel"),
                        json.dumps(c.get("ws_types", [])),
                        json.dumps(c.get("capabilities", [])),
                        c.get("notes"),
                    ),
                )
            for r in s.get("routes", []):
                await db.execute(
                    """
                    INSERT INTO device_strands (device_id, strand_id, mux_channel)
                    VALUES (?, ?, ?)
                    ON CONFLICT(device_id, strand_id) DO UPDATE SET mux_channel=excluded.mux_channel
                    """,
                    (r["device"], s["id"], int(r["channel"])),
                )

        if connections:
            await db.execute("DELETE FROM connections")
            for c in connections:
                await db.execute(
                    "INSERT INTO connections (aux_id, device_id, mux_id, mux_channel) VALUES (?, ?, ?, ?)",  # noqa: E501
                    (c["aux"], c.get("device"), c.get("mux"), c.get("channel")),
                )

        await db.execute("PRAGMA foreign_keys=ON")
        await db.commit()

    log.info(
        "Seeded %d hosts, %d devices, %d auxes, %d cameras, %d peripherals, %d strands from %s",
        len(hosts),
        len(devices),
        len(auxes),
        len(cameras),
        len(peripherals),
        len(strands),
        path,
    )


async def _existing_device_row(db: aiosqlite.Connection, device_id: str) -> dict[str, Any] | None:
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)) as cur:
        row = await cur.fetchone()
    return dict(row) if row else None


class _HubContext:
    """Per-seed state for ``power_hub`` validation: each host's declared hubs
    and protected paths, and the ``{url, port}`` already claimed by a device."""

    def __init__(
        self,
        db: aiosqlite.Connection,
        hosts: list[dict[str, Any]],
        protected_by_host: dict[str, list[str]],
    ) -> None:
        from hil_controller.adapters.um_smart_hub import hub_usb_paths

        self.db = db
        self.protected = dict(protected_by_host)
        self.hub_paths: dict[str, dict[str, str]] = {
            h["id"]: hub_usb_paths(h.get("power_up")) for h in hosts
        }
        self.claimed: dict[tuple[str, int], str] = {}

    async def _host(self, host_id: str) -> tuple[list[str], dict[str, str]]:
        if host_id not in self.hub_paths:  # a host only in the DB (web-created)
            from hil_controller.adapters.um_smart_hub import hub_usb_paths

            cur = await self.db.execute(
                "SELECT power_up_json, protected_usb_paths_json FROM hosts WHERE id=?",
                (host_id,),
            )
            row = await cur.fetchone()
            self.hub_paths[host_id] = hub_usb_paths(row[0]) if row else {}
            self.protected[host_id] = (
                normalise_protected(json.loads(row[1] or "[]")) if row else []
            )
        return self.protected.get(host_id, []), self.hub_paths[host_id]

    async def seed(
        self,
        device: dict[str, Any],
        runtime_values: dict[str, Any],
        existing: dict[str, Any] | None,
    ) -> str | None:
        hub_host = str(runtime_values.get("hub_host_id") or device.get("host_id") or "")
        protected, hub_paths = await self._host(hub_host)
        value = _seed_power_hub(
            device,
            runtime_values.get("hub_port_path"),
            existing,
            hub_paths=hub_paths,
            protected=protected,
            claimed=self.claimed,
        )
        if value:
            hub = json.loads(value)
            self.claimed[(hub["url"], int(hub["port"]))] = str(device.get("id"))
        return value


def _seed_power_hub(
    device: dict[str, Any],
    hub_port_path: str | None,
    existing: dict[str, Any] | None = None,
    *,
    hub_paths: dict[str, str] | None = None,
    protected: list[str] | None = None,
    claimed: dict[tuple[str, int], str] | None = None,
) -> str | None:
    """``power_hub`` as stored JSON; an invalid one is logged and not seeded.

    The Smart USB Hub's controller port (port 0 / USB port 1), a hub not
    declared on the device's USB host (``power_up.after_channels`` um-hub step),
    a ``hub_port_path`` that is not that hub's ``usb_path`` + ``.{port + 1}``,
    a protected path, and a ``{url, port}`` another device already claimed are
    refused here as well as in the API. The device itself is still seeded, with
    no ``power_hub``: its power switch then refuses to run (fail closed).

    ``hub_port_path`` is runtime-preserved, so a DUT moved by PATCH (new path +
    new ``power_hub``) without ``POST /v1/topology/save`` would otherwise meet
    its old YAML port on restart. When the YAML value does not fit the live path
    but the live ``power_hub`` does, the live one is kept (and logged).
    """
    from hil_controller.adapters.um_smart_hub import device_power_hub, validate_device_power

    def _validate(value: Any) -> dict[str, Any] | None:
        hub = validate_device_power(
            device.get("power_control"),
            value,
            hub_port_path=hub_port_path,
            protected_paths=protected or (),
            hub_paths=hub_paths if hub_paths is not None else {},
        )
        if hub and claimed is not None:
            other = claimed.get((hub["url"], int(hub["port"])))
            if other and other != str(device.get("id")):
                raise ValueError(
                    f"um-hub {hub['url']} port {hub['port']} is already the power of "
                    f"device {other}"
                )
        return hub

    try:
        hub = _validate(device.get("power_hub"))
    except ValueError as exc:
        live = device_power_hub(existing) if existing else None
        if live is not None:
            try:
                kept = _validate(live)
            except ValueError:
                kept = None
            if kept:
                log.warning(
                    "topology seed: device %s YAML power_hub does not fit the live "
                    "hub_port_path %s (%s); kept the live power_hub %s (save the topology)",
                    device.get("id"), hub_port_path, exc, kept,
                )
                return json.dumps(kept)
        log.error("topology seed: device %s power_hub not seeded: %s", device.get("id"), exc)
        return None
    return json.dumps(hub) if hub else None


def _merge_runtime_device_fields(
    existing: dict[str, Any] | None, device: dict[str, Any]
) -> dict[str, Any]:
    seeded = {
        "hub_host_id": device.get("hub_host_id") or device["host_id"],
        "hub_port_path": device.get("hub_port_path"),
        "solenoid_channel": device.get("solenoid_channel"),
        "usb_serial": device.get("usb_serial"),
        "bootsel_channel": device.get("bootsel_channel"),
        "bootsel_inverted": int(bool(device.get("bootsel_inverted", False))),
        "serial_port": device.get("serial_port"),
        "build_target": device.get("build_target"),
        "mac": _seed_mac(device),
        "chip": normalize_chip(device.get("chip")),
        "ws_board_id": _seed_text(device.get("ws_board_id")),
    }
    if not existing:
        return seeded
    merged = dict(seeded)
    for field in _RUNTIME_PRESERVED_DEVICE_FIELDS:
        existing_value = existing.get(field)
        if _is_present(existing_value):
            merged[field] = existing_value
    return merged


def _runtime_device_field_drift(
    existing: dict[str, Any], device: dict[str, Any], merged: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    drift: dict[str, dict[str, Any]] = {}
    seeded = {
        "hub_host_id": device.get("hub_host_id") or device["host_id"],
        "hub_port_path": device.get("hub_port_path"),
        "solenoid_channel": device.get("solenoid_channel"),
        "usb_serial": device.get("usb_serial"),
        "bootsel_channel": device.get("bootsel_channel"),
        "bootsel_inverted": int(bool(device.get("bootsel_inverted", False))),
        "serial_port": device.get("serial_port"),
        "build_target": device.get("build_target"),
        "mac": _seed_mac(device),
        "chip": normalize_chip(device.get("chip")),
        "ws_board_id": _seed_text(device.get("ws_board_id")),
    }
    for field in _RUNTIME_PRESERVED_DEVICE_FIELDS:
        db_value = existing.get(field)
        seed_value = seeded.get(field)
        if merged.get(field) != db_value:
            continue
        if _normalise_compare(db_value) == _normalise_compare(seed_value):
            continue
        drift[field] = {"db": db_value, "seed": seed_value}
    return drift


def _raw_device_macs(text: str) -> dict[str, str]:
    """``devices[*].mac`` exactly as written in the YAML text, keyed by device id.

    PyYAML (YAML 1.1) types an unquoted MAC made only of digits before the
    seeder sees it: ``10:06:12:18:34:56`` becomes a base-60 int,
    ``001122334455`` an octal one, ``101122334455`` a decimal one. The int alone
    cannot say which, so the scalar's own text is read from the node tree.
    """
    try:
        root = yaml.compose(text)
    except yaml.YAMLError:
        return {}
    out: dict[str, str] = {}
    if not isinstance(root, yaml.MappingNode):
        return out
    for key, value in root.value:
        if not (isinstance(key, yaml.ScalarNode) and key.value == "devices"):
            continue
        if not isinstance(value, yaml.SequenceNode):
            continue
        for item in value.value:
            if not isinstance(item, yaml.MappingNode):
                continue
            fields = {k.value: v for k, v in item.value if isinstance(k, yaml.ScalarNode)}
            node_id, node_mac = fields.get("id"), fields.get("mac")
            if isinstance(node_id, yaml.ScalarNode) and isinstance(node_mac, yaml.ScalarNode):
                out[str(node_id.value)] = str(node_mac.value)
    return out


def _restore_raw_macs(devices: Any, text: str) -> None:
    """Put back the written text of any device ``mac`` YAML 1.1 read as a number."""
    if not isinstance(devices, list):
        return
    numeric = [
        d for d in devices
        if isinstance(d, dict)
        and isinstance(d.get("mac"), int | float)
        and not isinstance(d.get("mac"), bool)
    ]
    if not numeric:
        return
    raw = _raw_device_macs(text)
    for d in numeric:
        written = raw.get(str(d.get("id")))
        if written is not None:
            log.warning(
                "device %s: quote mac %s in the topology file (YAML 1.1 reads it as a "
                "number); seeded from its text",
                d.get("id"), written,
            )
            d["mac"] = written


def _seed_text(value: Any) -> str | None:
    """A free-text topology value, stripped; None when empty."""
    text = str(value).strip() if value is not None else ""
    return text or None


def _seed_mac(device: dict[str, Any]) -> str | None:
    """The YAML ``mac`` in canonical form.

    An unparseable string is kept as written (a job then fails with a clear
    "recorded mac is not a MAC address" infra error). A number whose written
    text is unknown (YAML 1.1 typed an unquoted digit-only MAC, see
    :func:`_raw_device_macs`) is refused with an error and not seeded: guessing
    its base would record a wrong but valid-looking MAC.
    """
    raw = device.get("mac")
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        log.error(
            "device %s: mac was read as the number %r, not a MAC address; quote it in "
            "the topology file (mac: \"aa:bb:cc:dd:ee:ff\"). Not seeded",
            device.get("id"), raw,
        )
        return None
    try:
        return normalize_mac(raw)
    except ValueError:
        log.warning("device %s: mac %r is not a MAC address", device.get("id"), raw)
        return str(raw)


def _is_present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value != ""
    return True


def _normalise_compare(value: Any) -> Any:
    if isinstance(value, str):
        return value or None
    return value


async def _seed_usb_ids(db: aiosqlite.Connection, device: dict) -> None:
    """Seed device_usb_ids from a device's usb_ids list or legacy usb block.

    Idempotent: re-running upserts last_seen_at and refreshes role/description,
    but does not duplicate rows (UNIQUE on device_id, vid, pid, iserial).
    """
    rows: list[dict] = []
    if "usb_ids" in device and isinstance(device["usb_ids"], list):
        rows = list(device["usb_ids"])
    elif "usb" in device and isinstance(device["usb"], dict):
        # Legacy single-id block — treat as one unknown-role row.
        rows = [
            {"vid": device["usb"].get("vid"), "pid": device["usb"].get("pid"), "role": "unknown"}
        ]

    if not rows:
        return

    now = _now_iso()
    device_id = device["id"]
    for r in rows:
        vid = (r.get("vid") or "").strip().lower()
        pid = (r.get("pid") or "").strip().lower()
        if not (vid and pid):
            continue
        iserial = r.get("iserial")
        role = r.get("role") or "unknown"
        description = r.get("description")
        bcd = r.get("bcd_device")

        # Upsert: if exact (device_id, vid, pid, iserial) row exists, refresh
        # role/description/last_seen; otherwise insert.
        async with db.execute(
            "SELECT id FROM device_usb_ids "
            "WHERE device_id=? AND vid=? AND pid=? AND COALESCE(iserial,'')=COALESCE(?,'')",
            (device_id, vid, pid, iserial),
        ) as cur:
            existing = await cur.fetchone()

        if existing:
            await db.execute(
                "UPDATE device_usb_ids "
                "SET role=?, description=COALESCE(?, description), "
                "    bcd_device=COALESCE(?, bcd_device), last_seen_at=? "
                "WHERE id=?",
                (role, description, bcd, now, existing[0]),
            )
        else:
            await db.execute(
                "INSERT INTO device_usb_ids "
                "(device_id, vid, pid, role, bcd_device, description, iserial, "
                " first_seen_at, last_seen_at, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'seeder')",
                (device_id, vid, pid, role, bcd, description, iserial, now, now),
            )
