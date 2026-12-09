"""GET /v1/hosts, GET /v1/hosts/{id}"""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from hil_controller import host_hardware
from hil_controller.auth.principal import Principal
from hil_controller.auth.tokens import require_auth
from hil_controller.db.connection import get_db

router = APIRouter(prefix="/v1/hosts", tags=["hosts"])
Auth = Annotated[Principal, Depends(require_auth)]


class HostSummary(BaseModel):
    id: str
    role: str
    addr: str
    transport: str
    status: str
    last_seen_at: str | None
    max_concurrent_jobs: int | None
    capabilities: list[str]
    device_count: int
    # Merged detected+override hardware, live load, and work-speed score.
    hardware: dict[str, Any] | None = None
    # Solenoid channels feeding a whole hub (never switched by the controller)
    # and the post-reboot power-up mode; see host_recovery.py.
    hub_feed_channels: list[int] = []
    power_up: dict[str, Any] | None = None
    # USB busids the controller never resets, flashes, opens or power-switches.
    protected_usb_paths: list[str] = []
    # Solenoid press timings set for this host (topology ``solenoid_timing``);
    # None = the defaults (see adapters/solenoid_hub.py SolenoidTiming).
    solenoid_timing: dict[str, Any] | None = None


def _power_fields(row: Any) -> dict[str, Any]:
    keys = row.keys()
    feeds = row["hub_feed_channels_json"] if "hub_feed_channels_json" in keys else None
    power_up = row["power_up_json"] if "power_up_json" in keys else None
    protected = row["protected_usb_paths_json"] if "protected_usb_paths_json" in keys else None
    timing = row["solenoid_timing_json"] if "solenoid_timing_json" in keys else None
    return {
        "hub_feed_channels": json.loads(feeds or "[]"),
        "power_up": json.loads(power_up) if power_up else None,
        "protected_usb_paths": json.loads(protected or "[]"),
        "solenoid_timing": json.loads(timing) if timing else None,
    }


class HostDetail(HostSummary):
    ssh_user: str
    devices: list[dict[str, Any]]
    recent_jobs: list[dict[str, Any]]


@router.get("", response_model=list[HostSummary])
async def list_hosts(request: Request, _auth: Auth) -> list[HostSummary]:
    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        async with db.execute(
            """
            SELECT h.*, COUNT(d.id) AS device_count
            FROM hosts h
            LEFT JOIN devices d ON d.host_id = h.id
            GROUP BY h.id
            ORDER BY h.id
            """
        ) as cur:
            rows = await cur.fetchall()
    return [
        HostSummary(
            id=r["id"],
            role=r["role"],
            addr=r["addr"],
            transport=r["transport"],
            status=r["status"],
            last_seen_at=r["last_seen_at"],
            max_concurrent_jobs=r["max_concurrent_jobs"],
            capabilities=json.loads(r["capabilities_json"]),
            device_count=r["device_count"],
            hardware=host_hardware.host_hw_view(dict(r)),
            **_power_fields(r),
        )
        for r in rows
    ]


@router.get("/{host_id}", response_model=HostDetail)
async def get_host(request: Request, host_id: str, _auth: Auth) -> HostDetail:
    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        async with db.execute("SELECT * FROM hosts WHERE id = ?", (host_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Host not found")

        async with db.execute(
            "SELECT * FROM devices WHERE host_id = ? ORDER BY id", (host_id,)
        ) as cur:
            device_rows = await cur.fetchall()

        async with db.execute(
            """
            SELECT id, state, result, created_at, finished_at
            FROM jobs WHERE assigned_host = ? ORDER BY created_at DESC LIMIT 10
            """,
            (host_id,),
        ) as cur:
            job_rows = await cur.fetchall()

    return HostDetail(
        id=row["id"],
        role=row["role"],
        addr=row["addr"],
        transport=row["transport"],
        status=row["status"],
        last_seen_at=row["last_seen_at"],
        max_concurrent_jobs=row["max_concurrent_jobs"],
        capabilities=json.loads(row["capabilities_json"]),
        device_count=len(device_rows),
        hardware=host_hardware.host_hw_view(dict(row)),
        **_power_fields(row),
        ssh_user=row["ssh_user"],
        devices=[dict(d) for d in device_rows],
        recent_jobs=[dict(j) for j in job_rows],
    )


# --------------------------------------------------------------------------- #
# usbip exportable busids                                                     #
# --------------------------------------------------------------------------- #


class UsbipExportable(BaseModel):
    busid: str
    vid: str
    pid: str
    description: str | None = None
    matched_device_id: str | None = None
    manufacturer: str | None = None
    product: str | None = None
    serial: str | None = None
    speed: str | None = None
    max_power: str | None = None
    num_interfaces: int | None = None
    device_class: str | None = None
    driver: str | None = None
    lsusb_description: str | None = None
    port_power_status: str | None = None
    port_connect_status: str | None = None
    port_status_text: str | None = None


class DevLinkEntry(BaseModel):
    name: str
    target: str


class DevLinks(BaseModel):
    """Stable /dev symlinks for serial capture + UF2/MSC flashing."""

    serial_by_id: list[DevLinkEntry] = []
    serial_by_path: list[DevLinkEntry] = []
    disk_by_id: list[DevLinkEntry] = []
    disk_by_label: list[DevLinkEntry] = []
    # USB-topology mirror; last-resort disambiguator only.
    disk_by_path: list[DevLinkEntry] = []


class UsbipExportableResponse(BaseModel):
    host_id: str
    daemon_listening: bool
    busids: list[UsbipExportable]
    error: str | None = None
    # Populated only for Arduino-tagged hosts (or hosts of arduino devices):
    # the persistent serial/disk paths a serial-capture or flashing skill
    # needs. ``null`` when the host doesn't qualify or collection failed.
    dev_links: DevLinks | None = None


@router.get("/{host_id}/usbip/exportable", response_model=UsbipExportableResponse)
async def list_exportable_busids(
    request: Request, host_id: str, _auth: Auth
) -> UsbipExportableResponse:
    """Run ``usbip list -l`` on the host and return what's exportable.

    Read-only — does not bind anything. Joins each busid against the
    ``devices`` table (matching on ``hub_port_path`` + ``hub_host_id``)
    so the UI can show "1-1.1.1.4 → mcu-feather-esp32s3-revtft".

    Returns ``daemon_listening=false`` (with the stderr blob in
    ``error``) when usbipd is down on the host — operators see that
    instead of a 500.
    """
    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        async with db.execute("SELECT * FROM hosts WHERE id = ?", (host_id,)) as cur:
            host_row = await cur.fetchone()
        if host_row is None:
            raise HTTPException(status_code=404, detail="Host not found")
        async with db.execute(
            "SELECT id, hub_port_path, capabilities_json FROM devices "
            "WHERE hub_host_id = ? OR (hub_host_id IS NULL AND host_id = ?)",
            (host_id, host_id),
        ) as cur:
            device_rows = await cur.fetchall()
    busid_to_device = {r["hub_port_path"]: r["id"] for r in device_rows if r["hub_port_path"]}
    # Arduino-tagged hosts (or hosts of arduino devices) also get their stable
    # /dev serial + disk symlinks, for serial-capture / flashing skills.
    wants_dev_links = "arduino" in json.loads(host_row["capabilities_json"]) or any(
        "arduino" in json.loads(r["capabilities_json"]) for r in device_rows
    )

    registry = getattr(request.app.state, "host_registry", None)
    if registry is None:
        raise HTTPException(
            status_code=503, detail="host registry not configured on this controller"
        )
    try:
        transport = registry.transport_for(host_id)
    except (KeyError, AttributeError) as exc:
        raise HTTPException(status_code=503, detail=f"no transport for host: {exc}")

    from hil_controller.adapters.usbip_inventory import query_host_busids

    inventory = await query_host_busids(
        transport,
        host_id=host_id,
        device_busid_map=busid_to_device,
        include_dev_links=wants_dev_links,
    )
    dev_links = None
    if inventory.dev_links is not None:
        dev_links = DevLinks(
            serial_by_id=[DevLinkEntry(**e) for e in inventory.dev_links.serial_by_id],
            serial_by_path=[DevLinkEntry(**e) for e in inventory.dev_links.serial_by_path],
            disk_by_id=[DevLinkEntry(**e) for e in inventory.dev_links.disk_by_id],
            disk_by_label=[DevLinkEntry(**e) for e in inventory.dev_links.disk_by_label],
            disk_by_path=[DevLinkEntry(**e) for e in inventory.dev_links.disk_by_path],
        )
    return UsbipExportableResponse(
        host_id=inventory.host_id,
        daemon_listening=inventory.daemon_listening,
        dev_links=dev_links,
        busids=[
            UsbipExportable(
                busid=b.busid,
                vid=b.vid,
                pid=b.pid,
                description=b.description or None,
                matched_device_id=b.matched_device_id,
                manufacturer=b.manufacturer,
                product=b.product,
                serial=b.serial,
                speed=b.speed,
                max_power=b.max_power,
                num_interfaces=b.num_interfaces,
                device_class=b.device_class,
                driver=b.driver,
                lsusb_description=b.lsusb_description,
                port_power_status=b.port_power_status,
                port_connect_status=b.port_connect_status,
                port_status_text=b.port_status_text,
            )
            for b in inventory.busids
        ],
        error=inventory.error,
    )


@router.post("/{host_id}/power-up")
async def power_up_host_route(request: Request, host_id: str, _auth: Auth) -> dict[str, Any]:
    """Bring the host's USB tree up and verify it (the post-reboot routine).

    Run it after a MANUAL reboot of a bench host (the auto-reboot path runs it
    itself). It follows the host's ``power_up`` (cascade or sequential), never
    switches a hub-feed channel, and then checks that every expected hub
    enumerated (``power_up.expect_hubs`` plus the parent hubs of always-powered
    devices). ``ok: false`` with ``missing_hubs`` means a hub stayed dark: power
    it by hand (its feed channel, or a smart hub's own port control).

    When the host was flagged ``reboot_required`` (a USB wedge), a successful
    power-up clears that flag and the wedge-flagged devices; a power-up with a
    dark hub sets the host available again but keeps those devices unavailable
    with a reason naming the hub.

    Refused (409) while jobs run on the host: the sequential mode switches device
    channels off again, which would cut a running DUT.
    """
    from hil_controller import host_recovery

    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        cur = await db.execute("SELECT id, status, transport FROM hosts WHERE id=?", (host_id,))
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Host not found")
    if (row["transport"] or "ssh") in ("none", "esp-usbip-bridge"):
        raise HTTPException(
            status_code=409, detail=f"host {host_id} has no shell transport to power up"
        )
    active = await host_recovery.host_active_job_count(db_path, host_id)
    if active:
        raise HTTPException(
            status_code=409,
            detail=f"host {host_id} has {active} job(s) in flight; power-up refused",
        )
    registry = getattr(request.app.state, "host_registry", None)
    try:
        transport = registry.transport_for(host_id) if registry is not None else None
    except KeyError:
        transport = None
    if transport is None:
        raise HTTPException(status_code=409, detail=f"no transport for host {host_id}")
    plan = await host_recovery.host_power_plan(db_path, host_id)
    result = await host_recovery.power_up_host(transport, **plan.kwargs())
    body = {"host_id": host_id, **result.as_dict(), "recovery": None}
    if result.ok or row["status"] == "reboot_required":
        # A whole tree clears wedge / dark-hub flags whatever the host status;
        # a dark hub on a reboot_required host stops the reboot loop.
        body["recovery"] = await host_recovery.apply_power_up_result(db_path, host_id, result)
    return body
