"""FastAPI app factory and uvicorn entry point."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI

log = logging.getLogger(__name__)


def create_app(db_path: str | None = None, topology_file: str | None = None) -> FastAPI:
    from hil_controller.config import get_settings

    settings = get_settings()
    _db_path = db_path or settings.db_path
    _topology_file = topology_file if topology_file is not None else settings.topology_file

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from hil_controller.db.connection import init_db
        from hil_controller.queue.events import EventBus
        from hil_controller.queue.leases import startup_sweep
        from hil_controller.queue.scheduler import Scheduler
        from hil_controller.topology.seeder import seed_topology

        await init_db(_db_path)
        await seed_topology(_db_path, _topology_file)
        await startup_sweep(_db_path)

        event_bus = EventBus()

        host_registry = None
        if _topology_file:
            from hil_controller.hosts.registry import RealHostRegistry

            host_registry = RealHostRegistry(topology_file=_topology_file, db_path=_db_path)
            host_registry.load()
            # Hosts/devices/strands added or edited in the web UI live only in the DB.
            await host_registry.refresh_from_db()

        scheduler = Scheduler(db_path=_db_path, event_bus=event_bus, host_registry=host_registry)
        await scheduler.start()

        # Device-availability reconciler (self-heals temporary outages). Only
        # started when a topology is configured (i.e. a real bench), so headless
        # runs and the test suite don't spin a background timer that never quits.
        reconciler = None
        if _topology_file:
            from hil_controller import host_recovery
            from hil_controller.availability_reconciler import AvailabilityReconciler
            from hil_controller.hosts.esp_bridge import bridge_client_of

            # Reboot fn for wedged-host recovery: build the host's transport from
            # the registry and run reboot_host (device channels off -> reboot ->
            # bring-up; hub-feed channels never touched). Gated by
            # HIL_AUTO_HOST_REBOOT inside recover_wedged_hosts.
            async def _always_on_nodes(host_id: str, feeds: frozenset[int]) -> list[str]:
                """Nodes of the host's devices with no switchable channel of their own
                (always powered, or behind a hub-feed channel): checked passively
                after a cascade bring-up."""
                from hil_controller.db.connection import get_db

                async with get_db(_db_path) as db:
                    cur = await db.execute(
                        "SELECT solenoid_channel, serial_port FROM devices "
                        "WHERE (host_id=? OR hub_host_id=?) AND serial_port IS NOT NULL "
                        "AND serial_port != ''",
                        (host_id, host_id),
                    )
                    rows = await cur.fetchall()
                return sorted(
                    r["serial_port"]
                    for r in rows
                    if r["solenoid_channel"] is None or int(r["solenoid_channel"]) in feeds
                )

            async def _channel_nodes(host_id: str) -> list[tuple[int, str]]:
                """(solenoid_channel, by-path node) for the host's devices, channel-sorted.

                Drives the gentle sequential per-channel bring-up after a reboot (one
                channel at a time, avoiding the all_on dwc_otg storm)."""
                from hil_controller.db.connection import get_db

                rows: list[tuple[int, str]] = []
                async with get_db(_db_path) as db:
                    cur = await db.execute(
                        "SELECT solenoid_channel, serial_port FROM devices "
                        "WHERE (host_id=? OR hub_host_id=?) AND solenoid_channel IS NOT NULL",
                        (host_id, host_id),
                    )
                    for r in await cur.fetchall():
                        rows.append((int(r["solenoid_channel"]), r["serial_port"] or ""))
                # dedupe channels (multiple device rows can share one), sort for determinism
                seen: dict[int, str] = {}
                for ch, node in rows:
                    seen.setdefault(ch, node)
                return sorted(seen.items())

            async def _reboot_host(host_id: str) -> bool:
                if host_registry is None:
                    return False
                try:
                    transport = host_registry.transport_for(host_id)
                except KeyError:
                    return False
                if bridge_client_of(transport) is not None:
                    # An esp-usbip-bridge has no shell to `sudo reboot`; leave it
                    # flagged for an operator (power-cycle the bridge itself).
                    log.warning("host %s is an esp-usbip-bridge: no automatic reboot", host_id)
                    return False
                # Only device-record channels are ever switched, never a channel
                # that feeds a whole hub (host hub_feed_channels, e.g. rpi-hil003
                # ch0); the host's power_up picks sequential vs cascade bring-up.
                feeds, power_up = await host_recovery.host_power_layout(_db_path, host_id)
                channel_nodes = [
                    (ch, node) for ch, node in await _channel_nodes(host_id) if ch not in feeds
                ]
                return await host_recovery.reboot_host(
                    transport,
                    channel_nodes=channel_nodes,
                    hub_feed_channels=sorted(feeds),
                    power_up=power_up,
                    device_nodes=await _always_on_nodes(host_id, feeds),
                )

            # Presence probe: is the device actually back on its host? Lets the
            # reconciler auto-clear a temporary outage once the device
            # re-enumerates. Power switching during the probe (solenoid channel /
            # bridge port) is on by default; HIL_AVAIL_ACTIVE_PROBE=false opts out,
            # and the reconciler then only observes and records why a device is
            # absent.
            # Presence first: an already-enumerated device is never switched;
            # HIL_AVAIL_FORCE_POWER_PROBE=true (or a device's force_power_probe)
            # skips that pre-check. Shared solenoid channels are never switched
            # without the per-device field.
            active_probe = bool(settings.avail_active_probe)
            force_power_probe = bool(settings.avail_force_power_probe)
            log.info(
                "availability reconciler presence probe: %s",
                (
                    "ACTIVE, presence first (switches solenoid/bridge port power only "
                    "for absent devices)"
                    if not force_power_probe
                    else "ACTIVE, forced (HIL_AVAIL_FORCE_POWER_PROBE: always switches "
                    "power, except shared solenoid channels)"
                )
                if active_probe
                else "passive (never switches power)",
            )
            _transport_for = host_registry.transport_for if host_registry is not None else None
            _presence_probe = host_recovery.make_presence_probe(
                _db_path,
                _transport_for,
                active_power=active_probe,
                force_power_probe=force_power_probe,
            )

            reconciler = AvailabilityReconciler(
                db_path=_db_path, probe=_presence_probe, host_reboot_fn=_reboot_host
            )
            await reconciler.start()

        # Host hardware monitor: auto-detect each host's real board model/specs
        # (so /v1/targets stops calling every SBC "pi5") and refresh live load
        # every host_load_s. Only with a topology (real bench) + when enabled.
        hw_monitor = None
        if _topology_file and host_registry is not None and settings.host_hw_enabled:
            from hil_controller.host_hardware_monitor import HostHardwareMonitor

            hw_monitor = HostHardwareMonitor(_db_path, host_registry)
            await hw_monitor.start()

        app.state.db_path = _db_path
        app.state.topology_file = _topology_file
        app.state.event_bus = event_bus
        app.state.scheduler = scheduler
        app.state.host_registry = host_registry
        app.state.availability_reconciler = reconciler
        app.state.host_hardware_monitor = hw_monitor

        if settings.upnp_enabled:
            from hil_controller.upnp import open_port

            await open_port(settings.port, settings.port, settings.upnp_lease_seconds)

        log.info("hil-controller started, db=%s", _db_path)
        yield

        if hw_monitor is not None:
            await hw_monitor.stop()
        if reconciler is not None:
            await reconciler.stop()
        await scheduler.stop()
        if settings.upnp_enabled:
            from hil_controller.upnp import close_port

            await close_port(settings.port)
        log.info("hil-controller stopped")

    app = FastAPI(
        title="HIL Controller",
        version="0.1.0",
        lifespan=lifespan,
    )

    from fastapi.staticfiles import StaticFiles

    from hil_controller.api.auxes import router as aux_router
    from hil_controller.api.bridges import router as bridges_router
    from hil_controller.api.cameras import router as cameras_router
    from hil_controller.api.devices import router as devices_router
    from hil_controller.api.firmware import router as firmware_router
    from hil_controller.api.health import router as health_router
    from hil_controller.api.hosts import router as hosts_router
    from hil_controller.api.jobs import router as jobs_router
    from hil_controller.api.leases import router as leases_router
    from hil_controller.api.strands import router as strands_router
    from hil_controller.api.targets import router as targets_router
    from hil_controller.api.topology import router as topology_router
    from hil_controller.api.twins import router as twins_router
    from hil_controller.web.bridges_views import router as bridges_web_router
    from hil_controller.web.ops_views import router as ops_router
    from hil_controller.web.router import router as web_router
    from hil_controller.web.twins_views import router as twins_web_router

    app.include_router(health_router)
    app.include_router(jobs_router)
    from hil_controller.api.job_profiles import router as job_profiles_router
    app.include_router(job_profiles_router)
    app.include_router(hosts_router)
    app.include_router(devices_router)
    app.include_router(aux_router)
    app.include_router(cameras_router)
    app.include_router(topology_router)
    app.include_router(twins_router)
    app.include_router(bridges_router)
    app.include_router(strands_router)
    app.include_router(leases_router)
    app.include_router(targets_router)
    app.include_router(firmware_router)
    app.include_router(bridges_web_router)  # before twins: /ui/twins/{id} would shadow
    app.include_router(ops_router)  # before web_router: its /ui/jobs/{job_id} would shadow
    app.include_router(web_router)
    app.include_router(twins_web_router)

    _static = Path(__file__).parent / "web" / "static"
    app.mount("/ui/static", StaticFiles(directory=str(_static)), name="ui-static")

    return app


def cli() -> None:
    import uvicorn

    from hil_controller.config import get_settings

    settings = get_settings()
    uvicorn.run(
        "hil_controller.main:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        reload=False,
        log_config=None,
        log_level="info",
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    cli()
