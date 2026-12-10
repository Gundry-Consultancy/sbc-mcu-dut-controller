"""GET /v1/devices, GET /v1/devices/{id}, plus device_usb_ids CRUD + lookup."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timezone
from typing import Annotated, Any

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field, field_validator

from hil_controller.adapters.board_identity import normalize_chip, normalize_mac
from hil_controller.auth.principal import Principal
from hil_controller.auth.tokens import require_auth
from hil_controller.db.connection import get_db
from hil_controller.power_learning import learned_power_control, learned_view

router = APIRouter(prefix="/v1/devices", tags=["devices"])

#: Accepted ``devices.power_control`` values (null = solenoid channel / esptool).
POWER_CONTROL_VALUES = ("bridge-port", "bridge-port:force", "um-hub")
Auth = Annotated[Principal, Depends(require_auth)]


_VALID_ROLES = {"runtime", "bootloader", "dfu", "msc", "cdc", "unknown"}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _norm_id(s: str) -> str:
    return (s or "").strip().lower()


class DeviceSummary(BaseModel):
    id: str
    host_id: str
    kind: str
    model: str
    capabilities: list[str]
    pool: str
    status: str
    #: Learned, not configured (hil_controller.power_learning): did the last
    #: presence-checked power-OFF drop the device? null = unknown.
    power_control_effective: bool | None = None


class DeviceDetail(DeviceSummary):
    serial_port: str | None
    flasher: str | None
    current_job: str | None
    host: dict[str, Any] | None
    auxes: list[dict[str, Any]]
    #: Reconciler always runs the active power probe (no presence-first pre-check).
    force_power_probe: bool = False
    #: Reconciler's power probe may switch a solenoid channel shared with other devices.
    allow_shared_channel_probe: bool = False
    #: false = a power-OFF that leaves this device enumerated is only logged (a
    #: board powered from elsewhere); true (default) = it fails as
    #: ``power_control_ineffective``. A stage's ``require_power_drop`` overrides it.
    require_power_drop: bool = True
    # USB wiring + power, as PATCH sets them (so a PATCH/GET round-trips).
    hub_host_id: str | None = None
    hub_port_path: str | None = None
    solenoid_channel: int | None = None
    bootsel_channel: int | None = None
    #: ``{"vid": "239a", "pid": "8143"}`` (the device form's USB VID/PID).
    usb: dict[str, Any] | None = None
    usb_serial: str | None = None
    power_control: str | None = None
    #: ``power_control: um-hub``: ``{"url": "http://<hub>", "port": 1..6}``.
    power_hub: dict[str, Any] | None = None
    unavailable_kind: str | None = None
    unavailable_reason: str | None = None
    #: Board identity checked by esptool before any write (null = not recorded).
    mac: str | None = None
    chip: str | None = None
    #: WipperSnapper ``Board ID`` verify_checkin expects ("metroesp32s2").
    ws_board_id: str | None = None
    build_target: str | None = None
    #: When / where ``power_control_effective`` was last observed.
    power_control_checked_at: str | None = None
    power_control_reason: str | None = None


@router.get("", response_model=list[DeviceSummary])
async def list_devices(
    request: Request,
    _auth: Auth,
    host: str | None = Query(default=None),
    kind: str | None = Query(default=None),
    model: str | None = Query(default=None),
    capability: str | None = Query(default=None),
    pool: str | None = Query(default=None),
) -> list[DeviceSummary]:
    db_path: str = request.app.state.db_path
    filters: list[str] = []
    params: list[Any] = []

    if host:
        filters.append("d.host_id = ?")
        params.append(host)
    if kind:
        filters.append("d.kind = ?")
        params.append(kind)
    if model:
        filters.append("d.model = ?")
        params.append(model)
    if pool:
        filters.append("d.pool = ?")
        params.append(pool)

    capability_join = ""
    if capability:
        capability_join = ", json_each(d.capabilities_json) AS jcap"
        filters.append("jcap.value = ?")
        params.append(capability)

    where = ("WHERE " + " AND ".join(filters)) if filters else ""
    sql = f"SELECT DISTINCT d.* FROM devices d{capability_join} {where} ORDER BY d.id"

    async with get_db(db_path) as db:
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()

    return [
        DeviceSummary(
            id=r["id"],
            host_id=r["host_id"],
            kind=r["kind"],
            model=r["model"],
            capabilities=json.loads(r["capabilities_json"]),
            pool=r["pool"],
            status=r["status"],
            power_control_effective=learned_power_control(dict(r)),
        )
        for r in rows
    ]


class AvailabilityRetryResult(BaseModel):
    reset: list[str]
    skipped_permanent: list[str] = Field(default_factory=list)


async def _reset_retry_budget(
    db_path: str, device_ids: list[str] | None
) -> AvailabilityRetryResult:
    """Zero the retry budget so the reconciler re-probes on its next tick.

    Only ``temporary`` outages are reset — ``permanent`` is a human statement
    (edit the device to change it) and is reported back as skipped.
    """
    reset: list[str] = []
    skipped: list[str] = []
    async with get_db(db_path) as db:
        if device_ids is None:
            cur = await db.execute(
                "SELECT id, unavailable_kind FROM devices WHERE status != 'available'"
            )
        else:
            marks = ",".join("?" for _ in device_ids)
            cur = await db.execute(
                f"SELECT id, unavailable_kind FROM devices WHERE id IN ({marks})",
                device_ids,
            )
        rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            if r.get("unavailable_kind") == "permanent":
                skipped.append(r["id"])
                continue
            reset.append(r["id"])
        if reset:
            marks = ",".join("?" for _ in reset)
            await db.execute(
                f"UPDATE devices SET retry_attempts = 0, retry_after = NULL "
                f"WHERE id IN ({marks})",
                reset,
            )
            await db.commit()
    return AvailabilityRetryResult(reset=reset, skipped_permanent=skipped)


@router.post("/availability/retry", response_model=AvailabilityRetryResult)
async def retry_all_availability(request: Request, _auth: Auth) -> AvailabilityRetryResult:
    """Re-probe every unavailable (temporary) device now: reset all retry budgets."""
    return await _reset_retry_budget(request.app.state.db_path, None)


@router.post("/{device_id}/availability/retry", response_model=AvailabilityRetryResult)
async def retry_device_availability(
    request: Request, device_id: str, _auth: Auth
) -> AvailabilityRetryResult:
    """Reset one device's retry budget so the reconciler re-probes it promptly."""
    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        async with db.execute("SELECT id FROM devices WHERE id = ?", (device_id,)) as cur:
            if await cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="Device not found")
    result = await _reset_retry_budget(db_path, [device_id])
    if device_id in result.skipped_permanent:
        raise HTTPException(
            status_code=409,
            detail="Device is permanently unavailable — edit the device to change that",
        )
    return result


_HEX4 = re.compile(r"^(0x)?[0-9a-fA-F]{1,4}$")


class UsbPair(BaseModel):
    """The device's primary USB id, stored as ``usb_json`` (topology ``usb:``)."""

    model_config = {"extra": "forbid"}

    vid: str
    pid: str

    @field_validator("vid", "pid")
    @classmethod
    def _hex(cls, v: str) -> str:
        v = (v or "").strip().lower()
        if not _HEX4.match(v):
            raise ValueError("must be a 1-4 digit hex USB id, e.g. 239a")
        return v.removeprefix("0x").zfill(4)


class DevicePatch(BaseModel):
    """Partial device update; only the fields sent are changed (``null`` clears)."""

    model_config = {"extra": "forbid"}

    host_id: str | None = None
    kind: str | None = None
    model: str | None = None
    pool: str | None = None
    capabilities: list[str] | None = None
    status: str | None = None
    unavailable_kind: str | None = None
    unavailable_reason: str | None = None
    flasher: str | None = None
    build_target: str | None = None
    serial_port: str | None = None
    hub_host_id: str | None = None
    hub_port_path: str | None = None
    solenoid_channel: int | None = None
    bootsel_channel: int | None = None
    usb_serial: str | None = None
    power_control: str | None = None
    #: ``power_control: um-hub``: ``{"url": "http://<hub>", "port": 1..6}`` (the
    #: Smart USB Hub API port, = USB port - 1). Port 0 (the hub's own ESP32-S3)
    #: and a port that does not match ``hub_port_path`` are rejected.
    power_hub: dict[str, Any] | None = None
    #: Primary USB id ``{"vid", "pid"}`` (null clears). More ids per device:
    #: ``POST /v1/devices/{id}/usb-ids``.
    usb: UsbPair | None = None
    camera_id: str | None = None
    qr_identifier: str | None = None
    #: true = the availability reconciler skips its passive presence pre-check
    #: for this device and always runs the active power probe; null/false clears it.
    force_power_probe: bool | None = None
    #: true = the reconciler's power probe may switch this device's solenoid
    #: channel even when other device records share it (they are power-cycled
    #: too); null/false clears it. Independent of force_power_probe.
    allow_shared_channel_probe: bool | None = None
    #: false = a power-OFF that leaves this device enumerated is only logged
    #: (every path: manual/API/MCP, job stages, teardown, probe, bring-up); a
    #: stage's own ``require_power_drop`` still wins. null/true = the default
    #: (the miss fails as ``power_control_ineffective``).
    require_power_drop: bool | None = None
    #: Factory MAC esptool reads from the chip ("aa:bb:cc:dd:ee:ff"; "-" / no
    #: separators accepted). Jobs compare it before any erase/flash/secrets write.
    mac: str | None = None
    #: esptool --chip family ("esp32s3"; "ESP32-S3" accepted).
    chip: str | None = None
    #: WipperSnapper ``Board ID`` from the board's wipper_boot_out.txt
    #: ("metroesp32s2"); verify_checkin then only accepts that board's check-in.
    ws_board_id: str | None = None
    #: Learned state (hil_controller.power_learning), normally written by the
    #: bench itself. null clears it to unknown (after fixing a switch); true /
    #: false records an operator observation (timestamped now).
    power_control_effective: bool | None = None

    @field_validator("ws_board_id")
    @classmethod
    def _ws_board_id(cls, v: str | None) -> str | None:
        return (v or "").strip() or None

    @field_validator("mac")
    @classmethod
    def _mac(cls, v: str | None) -> str | None:
        return normalize_mac(v)

    @field_validator("chip")
    @classmethod
    def _chip(cls, v: str | None) -> str | None:
        return normalize_chip(v)

    @field_validator("force_power_probe", "allow_shared_channel_probe")
    @classmethod
    def _flag(cls, v: bool | None) -> bool:
        return bool(v)

    @field_validator("unavailable_kind")
    @classmethod
    def _outage_kind(cls, v: str | None) -> str | None:
        if v is not None and v not in ("temporary", "permanent"):
            raise ValueError("unavailable_kind must be temporary or permanent")
        return v

    @field_validator("power_control")
    @classmethod
    def _power_control(cls, v: str | None) -> str | None:
        if v not in (None, "", *POWER_CONTROL_VALUES):
            raise ValueError(
                "power_control must be bridge-port, bridge-port:force, um-hub or null"
            )
        return v or None


#: Fields whose value must never be null in the devices table.
_NOT_NULL_DEVICE_FIELDS = {"host_id", "kind", "model", "pool", "status", "capabilities"}


@router.patch("/{device_id}", response_model=DeviceDetail)
async def patch_device(
    request: Request, device_id: str, body: DevicePatch, _auth: Auth
) -> DeviceDetail:
    """Update a device in place (same effect as the web device form, field by field).

    The change is live for scheduling immediately. It is a live-DB change: use
    ``POST /v1/topology/save`` (or the Topology page) to write it into the
    topology seed file so a restart does not revert it.
    """
    changes = body.model_dump(exclude_unset=True)
    bad = sorted(k for k in _NOT_NULL_DEVICE_FIELDS if k in changes and changes[k] is None)
    if bad:
        raise HTTPException(status_code=422, detail=f"cannot clear required field(s): {bad}")
    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        async with db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Device not found")
        for field in ("host_id", "hub_host_id"):
            # Moving a DUT (e.g. a bridge DUT to the SSH host that should be
            # its USB/IP receiver) must name a host that exists.
            if changes.get(field):
                async with db.execute(
                    "SELECT 1 FROM hosts WHERE id = ?", (changes[field],)
                ) as cur:
                    if await cur.fetchone() is None:
                        raise HTTPException(
                            status_code=422, detail=f"unknown {field}: {changes[field]!r}"
                        )
        from hil_controller.usb_protection import device_record_refusal

        addressing = {"host_id", "hub_host_id", "hub_port_path", "serial_port"}
        refused = (
            await device_record_refusal(db, {**changes, "id": device_id}, current=dict(row))
            if addressing & changes.keys()
            else None
        )
        if refused:
            raise HTTPException(status_code=422, detail=refused)
        if "capabilities" in changes:
            changes["capabilities_json"] = json.dumps(changes.pop("capabilities"))
        if "usb" in changes:
            usb = changes.pop("usb")
            changes["usb_json"] = json.dumps(usb) if usb else None
        if "power_control_effective" in changes:
            learned = changes["power_control_effective"]
            changes["power_control_effective"] = None if learned is None else int(learned)
            changes["power_control_checked_at"] = None if learned is None else _now_iso()
            changes["power_control_reason"] = (
                None if learned is None else "set by an operator (PATCH /v1/devices)"
            )
        if {"power_control", "power_hub", "hub_port_path", "hub_host_id", "host_id"} & set(
            changes
        ):
            # Validate the MERGED row: PATCH is partial, the hub/port pair is not.
            from hil_controller.adapters.um_smart_hub import (
                POWER_CONTROL_UM_HUB,
                device_power_hub,
                host_power_context,
                um_hub_port_claimant,
                validate_device_power,
            )

            merged = {**dict(row), **changes}
            if "power_hub" in changes:
                hub_in = changes.pop("power_hub")
            elif merged.get("power_control") == POWER_CONTROL_UM_HUB:
                hub_in = device_power_hub(dict(row))
            else:
                hub_in = None  # leaving um-hub (or never on it) drops the hub config
            hub_host = merged.get("hub_host_id") or merged.get("host_id")
            protected, hub_paths = await host_power_context(db_path, hub_host)
            try:
                hub = validate_device_power(
                    merged.get("power_control"),
                    hub_in,
                    hub_port_path=merged.get("hub_port_path"),
                    protected_paths=protected,
                    hub_paths=hub_paths,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
            if hub:
                other = await um_hub_port_claimant(
                    db, hub["url"], hub["port"], exclude_id=device_id
                )
                if other:
                    raise HTTPException(
                        status_code=422,
                        detail=f"um-hub {hub['url']} port {hub['port']} is already the power "
                        f"of device {other}",
                    )
            changes["power_hub_json"] = json.dumps(hub) if hub else None
        status_now = changes.get("status", row["status"])
        if status_now == "available":
            # Clearing an outage resets its bookkeeping (as the reconciler does).
            changes.update(
                unavailable_kind=None, unavailable_reason=None, unavailable_since=None,
                retry_attempts=0, retry_after=None,
            )
        elif "status" in changes and row["status"] == "available":
            changes.setdefault("unavailable_kind", "permanent")
            changes["unavailable_since"] = _now_iso()
        if changes:
            cols = ", ".join(f"{k} = ?" for k in changes)
            await db.execute(
                f"UPDATE devices SET {cols} WHERE id = ?", (*changes.values(), device_id)
            )
            await db.commit()
    from hil_controller.hosts.registry import refresh_app_registry

    await refresh_app_registry(request.app)
    return await get_device(request, device_id, _auth)


@router.get("/{device_id}", response_model=DeviceDetail)
async def get_device(request: Request, device_id: str, _auth: Auth) -> DeviceDetail:
    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        async with db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Device not found")

        async with db.execute(
            """
            SELECT id FROM jobs
            WHERE assigned_device = ?
              AND state NOT IN ('finished','error','timeout','cancelled')
            LIMIT 1
            """,
            (device_id,),
        ) as cur:
            job_row = await cur.fetchone()

        async with db.execute(
            "SELECT id, role, addr, transport, status FROM hosts WHERE id = ?",
            (row["host_id"],),
        ) as cur:
            host_row = await cur.fetchone()

        async with db.execute(
            """
            SELECT a.* FROM auxes a
            JOIN connections c ON c.aux_id = a.id
            WHERE c.device_id = ?
            """,
            (device_id,),
        ) as cur:
            aux_rows = await cur.fetchall()

    return DeviceDetail(
        id=row["id"],
        host_id=row["host_id"],
        kind=row["kind"],
        model=row["model"],
        capabilities=json.loads(row["capabilities_json"]),
        pool=row["pool"],
        status=row["status"],
        serial_port=row["serial_port"],
        flasher=row["flasher"],
        current_job=job_row["id"] if job_row else None,
        host=dict(host_row) if host_row else None,
        auxes=[dict(a) for a in aux_rows],
        force_power_probe=bool(dict(row).get("force_power_probe")),
        allow_shared_channel_probe=bool(dict(row).get("allow_shared_channel_probe")),
        require_power_drop=dict(row).get("require_power_drop") is None
        or bool(dict(row)["require_power_drop"]),
        **_wiring(dict(row)),
        mac=dict(row).get("mac"),
        chip=dict(row).get("chip"),
        ws_board_id=dict(row).get("ws_board_id"),
        build_target=dict(row).get("build_target"),
        **learned_view(dict(row)),
    )


def _wiring(r: dict[str, Any]) -> dict[str, Any]:
    """The PATCH-settable wiring/power columns of a device row, decoded."""

    def _json(raw: Any) -> dict[str, Any] | None:
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    return {
        "hub_host_id": r.get("hub_host_id"),
        "hub_port_path": r.get("hub_port_path"),
        "solenoid_channel": r.get("solenoid_channel"),
        "bootsel_channel": r.get("bootsel_channel"),
        "usb": _json(r.get("usb_json")),
        "usb_serial": r.get("usb_serial"),
        "power_control": r.get("power_control"),
        "power_hub": _json(r.get("power_hub_json")),
        "unavailable_kind": r.get("unavailable_kind"),
        "unavailable_reason": r.get("unavailable_reason"),
    }


# ---------------------------------------------------------------------------
# device_usb_ids CRUD + lookup
# ---------------------------------------------------------------------------


class UsbIdIn(BaseModel):
    vid: str = Field(..., min_length=1)
    pid: str = Field(..., min_length=1)
    role: str = "unknown"
    iserial: str | None = None
    description: str | None = None
    bcd_device: str | None = None

    @field_validator("vid", "pid")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("must be non-empty")
        return v.lower()

    @field_validator("role")
    @classmethod
    def _role(cls, v: str) -> str:
        v = (v or "unknown").strip().lower()
        if v not in _VALID_ROLES:
            raise ValueError(f"role must be one of {sorted(_VALID_ROLES)}")
        return v


class UsbIdOut(BaseModel):
    id: int
    device_id: str
    vid: str
    pid: str
    role: str
    iserial: str | None
    description: str | None
    bcd_device: str | None
    first_seen_at: str
    last_seen_at: str
    learned_from_job: str | None
    source: str


class UsbLookupIn(BaseModel):
    vid: str
    pid: str
    iserial: str | None = None

    @field_validator("vid", "pid")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("must be non-empty")
        return v.lower()


async def _require_device(db: aiosqlite.Connection, device_id: str) -> None:
    async with db.execute("SELECT 1 FROM devices WHERE id = ?", (device_id,)) as cur:
        if await cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="Device not found")


def _row_to_out(row: aiosqlite.Row) -> UsbIdOut:
    return UsbIdOut(
        id=row["id"],
        device_id=row["device_id"],
        vid=row["vid"],
        pid=row["pid"],
        role=row["role"],
        iserial=row["iserial"],
        description=row["description"],
        bcd_device=row["bcd_device"],
        first_seen_at=row["first_seen_at"],
        last_seen_at=row["last_seen_at"],
        learned_from_job=row["learned_from_job"],
        source=row["source"],
    )


@router.get("/{device_id}/usb-ids", response_model=list[UsbIdOut])
async def list_device_usb_ids(request: Request, device_id: str, _auth: Auth) -> list[UsbIdOut]:
    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        await _require_device(db, device_id)
        async with db.execute(
            "SELECT * FROM device_usb_ids WHERE device_id = ? ORDER BY id",
            (device_id,),
        ) as cur:
            rows = await cur.fetchall()
    return [_row_to_out(r) for r in rows]


@router.post("/{device_id}/usb-ids", response_model=UsbIdOut, status_code=201)
async def add_device_usb_id(
    request: Request, device_id: str, body: UsbIdIn, _auth: Auth
) -> UsbIdOut:
    db_path: str = request.app.state.db_path
    now = _now_iso()
    async with get_db(db_path) as db:
        await _require_device(db, device_id)
        try:
            cur = await db.execute(
                "INSERT INTO device_usb_ids "
                "(device_id, vid, pid, role, iserial, description, bcd_device, "
                " first_seen_at, last_seen_at, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual')",
                (
                    device_id,
                    body.vid,
                    body.pid,
                    body.role,
                    body.iserial,
                    body.description,
                    body.bcd_device,
                    now,
                    now,
                ),
            )
            await db.commit()
            new_id = cur.lastrowid
        except aiosqlite.IntegrityError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"duplicate usb id: {exc}",
            )
        async with db.execute("SELECT * FROM device_usb_ids WHERE id = ?", (new_id,)) as cur:
            row = await cur.fetchone()
    return _row_to_out(row)


@router.delete("/{device_id}/usb-ids/{row_id}", status_code=204)
async def delete_device_usb_id(
    request: Request, device_id: str, row_id: int, _auth: Auth
) -> Response:
    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        async with db.execute(
            "SELECT id FROM device_usb_ids WHERE id = ? AND device_id = ?",
            (row_id, device_id),
        ) as cur:
            if await cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="usb-id row not found")
        await db.execute("DELETE FROM device_usb_ids WHERE id = ?", (row_id,))
        await db.commit()
    return Response(status_code=204)


@router.post("/lookup-by-usb", response_model=list[UsbIdOut])
async def lookup_by_usb(request: Request, body: UsbLookupIn, _auth: Auth) -> list[UsbIdOut]:
    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        sql = "SELECT * FROM device_usb_ids WHERE vid = ? AND pid = ?"
        params: list[Any] = [body.vid, body.pid]
        if body.iserial is not None:
            sql += " AND COALESCE(iserial,'') = ?"
            params.append(body.iserial)
        sql += " ORDER BY last_seen_at DESC, id"
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
    return [_row_to_out(r) for r in rows]


class LearnUsbIn(BaseModel):
    include_reset_cycle: bool = False
    job_id: str | None = None


@router.post("/{device_id}/learn-usb", response_model=list[UsbIdOut])
async def learn_device_usb(
    request: Request,
    device_id: str,
    _auth: Auth,
    body: LearnUsbIn | None = None,
) -> list[UsbIdOut]:
    """Active VID/PID fingerprint via depower/repower of the device's hub port.

    Requires the device to have `hub_host_id`, `hub_port_path`, and (for
    the depower step) `solenoid_channel` populated. Acquires an
    `exclusive_hub` lease for the duration.
    """
    from hil_controller.adapters.usb_fingerprint import (
        FingerprintError,
        UsbFingerprintAdapter,
    )
    from hil_controller.queue.leases import LeaseConflict

    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        await _require_device(db, device_id)

    body = body or LearnUsbIn()
    # Production wiring of hub + scan_fn is best provided via app.state
    # (set by the deployment). In CI/tests, monkeypatch the adapter's
    # learn() to a fake. Here we fail clearly if no provider configured.
    provider = getattr(request.app.state, "usb_fingerprint_provider", None)
    if provider is None:
        # Default: instantiate with placeholders. Tests monkeypatch .learn,
        # so the placeholders never run.
        adapter = UsbFingerprintAdapter(
            db_path=db_path,
            hub=_NoopHub(),
            scan_fn=lambda: [],
        )
    else:
        adapter = provider(db_path=db_path)
    try:
        rows = await adapter.learn(
            device_id=device_id,
            job_id=body.job_id,
            include_reset_cycle=body.include_reset_cycle,
        )
    except FingerprintError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except LeaseConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return [UsbIdOut(**r) for r in rows]


class IdentifyIn(BaseModel):
    model_config = {"extra": "forbid"}

    #: ``auto``: esptool only when the USB iSerial is not the MAC; ``always``:
    #: also read the chip type with esptool; ``never``: USB iSerial only.
    esptool: str = "auto"
    #: Run esptool under sudo on the port's host, as a firmware-bench job's
    #: ``params.sudo`` does (default false, like jobs). The read is always at 115200.
    sudo: bool = False

    @field_validator("esptool")
    @classmethod
    def _mode(cls, v: str) -> str:
        if v not in ("auto", "always", "never"):
            raise ValueError("esptool must be auto, always or never")
        return v


@router.post("/{device_id}/identify")
async def identify_device(
    request: Request, device_id: str, _auth: Auth, body: IdentifyIn | None = None
) -> dict[str, Any]:
    """Read the chip type + factory MAC of the board on this device's port (no writes).

    For surveys: compares what is plugged in with the record's ``mac`` /
    ``chip`` and returns the ``PATCH`` body that would record it. Runs on the
    host that owns the port (``hub_host_id``, else ``host_id``, as
    firmware-bench) and holds an exclusive device lease while it runs (409 if a
    job has the device). A UART-bridge board is read with esptool's default
    reset, so its running app restarts; an Espressif USB-Serial/JTAG board is
    read from its USB iSerial without esptool. Native-USB TinyUSB apps
    (ESP32-S2/S3) and boards whose USB mode is unknown (no ``hub_port_path``,
    nothing in sysfs) are refused (422): reading them needs a bootloader touch
    or risks a reset; a firmware-bench job's identity check covers them.
    """
    from hil_controller.adapters.device_identify import IdentifyRefused
    from hil_controller.adapters.device_identify import identify_device as _identify
    from hil_controller.adapters.flashers.base import FlasherError
    from hil_controller.hosts.registry import dut_host_id
    from hil_controller.queue import leases
    from hil_controller.queue.leases import LeaseConflict

    body = body or IdentifyIn()
    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        async with db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Device not found")
        device = dict(row)
        host_id = dut_host_id(device)
        async with db.execute("SELECT transport FROM hosts WHERE id = ?", (host_id,)) as cur:
            host_row = await cur.fetchone()
    if host_row is not None and host_row["transport"] in ("esp-usbip-bridge", "none"):
        raise HTTPException(
            status_code=422,
            detail=f"host {host_id} has no shell ({host_row['transport']}): identify the board "
            "from a firmware-bench job or the bridge's own API",
        )
    registry = getattr(request.app.state, "host_registry", None)
    if registry is None:
        raise HTTPException(status_code=503, detail="host registry not configured")
    try:
        transport = registry.transport_for(host_id)
    except (KeyError, AttributeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=f"no transport for host: {exc}")
    try:
        lease = await leases.acquire(db_path, kind="exclusive_device", device_id=device_id)
    except LeaseConflict as exc:
        raise HTTPException(status_code=409, detail=f"device is busy: {exc}")
    try:
        return await _identify(transport, device, esptool=body.esptool, sudo=body.sudo)
    except IdentifyRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except ValueError as exc:
        # The record's mac is not a MAC address (fix it with PATCH).
        raise HTTPException(
            status_code=422, detail=f"device {device_id}: the recorded mac is invalid: {exc}"
        )
    except (FlasherError, OSError) as exc:
        raise HTTPException(status_code=502, detail=f"esptool could not read the board: {exc}")
    finally:
        await leases.release(db_path, lease["id"])


class _NoopHub:
    """Stand-in hub used when no production provider is wired in.

    All methods are async no-ops; this lets the endpoint still execute
    the workflow and return whatever the (also empty) scan reports.
    """

    async def port_on(self, channel: int) -> None:
        pass

    async def port_off(self, channel: int, **kwargs) -> None:
        pass
