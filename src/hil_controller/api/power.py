"""Manual power control and power read-back.

- ``GET  /v1/devices/{id}/power``      backend + read-back (Smart USB Hub port
                                        state incl. its start-up ``power_mode``)
- ``POST /v1/devices/{id}/power``      ``{"action": "on" | "off" | "cycle"}``
- ``GET  /v1/hosts/{id}/power-hubs``   read-only status of every Smart USB Hub
                                        the host's devices are powered from

One device's own port per call: there is no bulk switch. A device with a
running job is refused (409) unless ``force`` is set. Every action is audited.

Switching is authorised like job submission: the token must allow the
device's pool and carry ``trusted-firmware`` (the capability a firmware-bench
job, which power-cycles its DUT, needs). ``force`` (interrupting another
caller's running job) additionally needs the ``admin`` capability (the static
token has every capability).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from hil_controller.auth.principal import Principal
from hil_controller.auth.tokens import require_auth
from hil_controller.db.connection import get_db
from hil_controller.queue.worker import TERMINAL_STATES

router = APIRouter(tags=["power"])
Auth = Annotated[Principal, Depends(require_auth)]

#: Capability a token needs to switch power (same as a firmware-bench job).
SWITCH_CAPABILITY = "trusted-firmware"
#: Capability ``force`` needs on top (switching a device a running job holds).
FORCE_CAPABILITY = "admin"


def authorize_switch(auth: Principal, device: dict[str, Any], *, force: bool) -> None:
    """403 unless *auth* may switch *device*'s power (and use ``force``)."""
    pool = str(device.get("pool") or "public")
    if not auth.allows_pool(pool):
        raise HTTPException(
            status_code=403, detail=f"Pool '{pool}' not allowed for this token"
        )
    if not auth.has_capability(SWITCH_CAPABILITY):
        raise HTTPException(
            status_code=403,
            detail=f"switching device power requires {SWITCH_CAPABILITY} capability",
        )
    if force and not (auth.kind == "static" or auth.has_capability(FORCE_CAPABILITY)):
        raise HTTPException(
            status_code=403,
            detail=f"force (switching a device a running job holds) requires "
            f"{FORCE_CAPABILITY} capability or the static token",
        )


class PowerAction(BaseModel):
    model_config = {"extra": "forbid"}

    action: Literal["on", "off", "cycle"]
    #: ``cycle`` only: seconds the port stays off.
    off_s: float = Field(default=2.0, ge=0.0, le=30.0)
    #: Allow switching a device a running job holds (default: refuse with 409).
    force: bool = False


async def _device(db_path: str, device_id: str) -> dict[str, Any]:
    async with get_db(db_path) as db:
        async with db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)) as cur:
            row = await cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Device not found")
    return dict(row)


async def running_job(db_path: str, device_id: str) -> str | None:
    """The id of a non-terminal job assigned to the device, else None."""
    async with get_db(db_path) as db:
        async with db.execute(
            f"SELECT id FROM jobs WHERE assigned_device = ? "
            f"AND state NOT IN ({','.join('?' for _ in TERMINAL_STATES)}) LIMIT 1",
            (device_id, *sorted(TERMINAL_STATES)),
        ) as cur:
            row = await cur.fetchone()
    return row["id"] if row else None


async def _resolve(request: Request, device: dict[str, Any], source: str) -> Any:
    from hil_controller.device_power import NoPowerControlError, resolve_device_power

    try:
        return await resolve_device_power(
            device,
            getattr(request.app.state, "host_registry", None),
            db_path=request.app.state.db_path,
            source=source,
        )
    except NoPowerControlError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except KeyError as exc:
        raise HTTPException(status_code=409, detail=f"unknown hub host: {exc}") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/v1/devices/{device_id}/power")
async def get_device_power(request: Request, device_id: str, _auth: Auth) -> dict[str, Any]:
    """The device's power backend and its read-back (read-only, switches nothing)."""
    device = await _device(request.app.state.db_path, device_id)
    power = await _resolve(request, device, "api:read")
    return {"device_id": device_id, **(await power.state())}


@router.post("/v1/devices/{device_id}/power")
async def post_device_power(
    request: Request, device_id: str, body: PowerAction, auth: Auth
) -> dict[str, Any]:
    """Switch the device's own port on / off, or power-cycle it (audited).

    A Smart USB Hub switch is only reported as done when the hub's read-back
    agrees; on any hub error the response is 502 and no state change is claimed.
    """
    from hil_controller.device_power import DevicePowerError, audit_manual

    db_path: str = request.app.state.db_path
    device = await _device(db_path, device_id)
    authorize_switch(auth, device, force=body.force)
    job = await running_job(db_path, device_id)
    if job and not body.force:
        raise HTTPException(
            status_code=409,
            detail=f"device {device_id} is held by running job {job}; send force=true to "
            "switch it anyway",
        )
    source = f"api:{auth.subject or auth.kind}"
    power = await _resolve(request, device, source)
    from hil_controller.power_learning import learn_power_control

    try:
        async with learn_power_control(db_path, device_id, source=f"manual {source}"):
            note = await power.act(body.action, off_s=body.off_s)
    except DevicePowerError as exc:
        await audit_manual(db_path, power, body.action, source=source, ok=False, error=str(exc))
        raise HTTPException(
            status_code=502, detail=f"{power.label}: {body.action} failed: {exc}"
        ) from None
    await audit_manual(db_path, power, body.action, source=source, ok=True)
    return {
        "device_id": device_id,
        "action": body.action,
        "ok": True,
        # OFF verification: "Verified: ..." / "OFF not verified (...)" / a warning.
        "verification": note,
        "state": await power.state(),
    }


@router.get("/v1/hosts/{host_id}/power-hubs")
async def get_host_power_hubs(request: Request, host_id: str, _auth: Auth) -> dict[str, Any]:
    """Read-only status of the Smart USB Hubs powering this host's devices.

    Per hub: fw, uptime, reset reason, ``s3_usb_connected`` and every port's
    ``enabled`` / ``occupied`` / ``fault`` / volts / mA and start-up
    ``power_mode`` (``manual`` | ``boot`` | ``connect``). The controller never
    writes ``power_mode``; it is an operator setting on the hub.
    """
    from hil_controller.adapters.um_smart_hub import um_hub_ports_for_host, um_hub_status

    db_path: str = request.app.state.db_path
    async with get_db(db_path) as db:
        async with db.execute("SELECT 1 FROM hosts WHERE id = ?", (host_id,)) as cur:
            if await cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="Host not found")
    ports = await um_hub_ports_for_host(db_path, host_id)
    by_url: dict[str, list[dict[str, Any]]] = {}
    for p in ports:
        by_url.setdefault(p["url"], []).append(p)
    hubs = [await um_hub_status(url, devices=devs) for url, devs in by_url.items()]
    return {"host_id": host_id, "hubs": hubs}
