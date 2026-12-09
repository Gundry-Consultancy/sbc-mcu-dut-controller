"""SolenoidHubAdapter — async facade over the MCP23017 hub-control helper.

The Adafruit 8-channel solenoid driver (product #6318) at I²C ``0x20`` on
``rpi-displays`` powers each USB hub port's soft-latching button. The
synchronous driver lives in ``vendor/hil-detection/usb_hub.py``; this
adapter calls a small CLI wrapper around it (``solenoid_hub_cli.py``
deployed to ``/opt/hil/`` on the bench) over a :class:`HostTransport`.

Public surface mirrors what :class:`UsbFingerprintAdapter` already
expects in its ``hub`` provider slot, so wiring this in finally turns
``/v1/devices/{id}/learn-usb`` from a no-op into a real depower/repower
capture::

    async def all_off()
    async def port_on(channel)
    async def port_off(channel, *, hold_s=1.0)
    async def samd51_uf2(channel)       # double-tap timings

Channel numbering matches ``device.solenoid_channel`` from topology YAML
(0..7). All eight channels are operational per OQ9 stakeholder
directive — the adapter does not gate writes on a per-channel "known
good" flag.

**Hub-feed guard.** A host's ``hub_feed_channels`` (topology; rpi-hil003 ch0
powers a whole cascaded hub) are never cut. Pass them as
``hub_feed_channels=`` and the adapter itself refuses ``port_off`` /
``power_cycle`` / ``samd51_uf2`` / ``bootsel_entry`` on them
(:class:`HubFeedChannelError`), and ``all_off`` presses OFF only on the other
bank-A channels instead of the CLI's blanket ``all_off``. The guard lives here,
not at the call sites, so every route (web buttons, stages, recovery, learn-usb)
gets it. ``port_on`` stays allowed: an ON pulse never cuts power (a short press
does not toggle the latch). :func:`solenoid_hub_for_host` builds the adapter
with the host's feeds loaded from the DB.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from typing import Any

log = logging.getLogger(__name__)

# Standard absolute path to the CLI helper on every bench host. Override
# via :class:`SolenoidHubAdapter`(cli_path=...) for non-standard layouts
# (e.g. running the cli straight out of a dev checkout).
DEFAULT_CLI_PATH = "/opt/hil/solenoid_hub_cli.py"


class SolenoidHubError(RuntimeError):
    """The hub CLI call failed."""


class HubFeedChannelError(SolenoidHubError):
    """Refused: the channel feeds a whole downstream hub (host ``hub_feed_channels``)."""


#: Bank A: the power-latch channels ``all_off`` covers.
POWER_CHANNELS = range(0, 8)


def _channel_arg(channel: int) -> str:
    """Stringify a channel index, with a validity check (0..15).

    MCP23017 port A = channels 0..7 (power-latch solenoids); port B = 8..15
    (matching Pico BOOTSEL presses, B = A + 8).
    """
    if not (0 <= channel <= 15):
        raise ValueError(f"solenoid channel out of range (0..15): {channel}")
    return str(channel)


class SolenoidHubAdapter:
    """Run the solenoid hub CLI on the host that owns the MCP23017."""

    def __init__(
        self,
        *,
        transport: Any,
        cli_path: str = DEFAULT_CLI_PATH,
        python: str = "python3",
        sudo: bool = False,
        hub_feed_channels: Iterable[int] = (),
    ) -> None:
        self.transport = transport
        self.cli_path = cli_path
        self.python = python
        self._sudo = sudo
        #: Channels that power a whole hub: never switched OFF by this adapter.
        self.hub_feed_channels: frozenset[int] = frozenset(int(c) for c in hub_feed_channels)

    def _refuse_feed(self, channel: int, what: str) -> None:
        if int(channel) in self.hub_feed_channels:
            raise HubFeedChannelError(
                f"solenoid {what} refused: ch {channel} feeds a whole hub on this host "
                "(hub_feed_channels); the controller never cuts it"
            )

    # ------------------------------------------------------------------ #
    # Internal                                                            #
    # ------------------------------------------------------------------ #

    def _argv(self, *args: str) -> list[str]:
        base: list[str] = []
        if self._sudo:
            base.append("sudo")
        base.extend([self.python, self.cli_path])
        base.extend(args)
        return base

    async def _call(self, *args: str, what: str) -> str:
        argv = self._argv(*args)
        result = await self.transport.exec(argv)
        if result.exit_status != 0:
            raise SolenoidHubError(
                f"solenoid {what} failed (exit {result.exit_status}): "
                f"{(result.stderr or result.stdout or '').strip()[:200]}"
            )
        return result.stdout or ""

    # ------------------------------------------------------------------ #
    # Public API — matches the UsbFingerprintAdapter `hub` contract       #
    # ------------------------------------------------------------------ #

    async def all_off(self) -> list[int]:
        """Send the OFF sequence to every hub port except hub feeds.

        With no hub feeds this is the CLI's ``all_off``. With feeds, it presses
        OFF on each other bank-A channel in turn and leaves the feeds as found.
        Returns the channels switched off.
        """
        if not self.hub_feed_channels:
            await self._call("all_off", what="all_off")
            return list(POWER_CHANNELS)
        switched = [c for c in POWER_CHANNELS if c not in self.hub_feed_channels]
        log.warning(
            "solenoid all_off: skipping hub-feed channel(s) %s", sorted(self.hub_feed_channels)
        )
        for ch in switched:
            await self.port_off(ch)
        return switched

    async def port_on(self, channel: int) -> None:
        """Pulse the channel's button to bring the hub port up."""
        await self._call("port_on", _channel_arg(channel), what=f"port_on({channel})")

    async def port_off(
        self,
        channel: int,
        *,
        hold_s: float = 1.0,
        post_off_s: float = 0.0,
        presses: int = 2,
        gap_s: float = 0.12,
    ) -> None:
        """Send the OFF sequence; ``hold_s`` overrides the long OFF pulse.

        A latching solenoid can miss a single pulse, so the OFF is pressed
        ``presses`` times (default **2**) with a ``gap_s`` (default **120 ms**)
        gap — reliable single-channel actuation. ``post_off_s`` adds a settle
        *after the final* OFF press so the port fully depowers (capacitors
        discharge) before it's treated as off — important when the OFF is meant
        to recover a wedged native-USB board.
        """
        import asyncio

        self._refuse_feed(channel, "port_off")
        n = max(1, presses)
        for i in range(n):
            if i:
                await asyncio.sleep(gap_s)
            args = ["port_off", _channel_arg(channel), "--off-duration", str(hold_s)]
            if post_off_s > 0 and i == n - 1:  # depower settle only after the last press
                args += ["--post-off-s", str(post_off_s)]
            await self._call(*args, what=f"port_off({channel}) press {i + 1}/{n}")

    async def samd51_uf2(self, channel: int) -> None:
        """SAMD51 double-tap: short ON, ~100 ms gap, ~300 ms OFF pulse."""
        self._refuse_feed(channel, "samd51_uf2")
        await self._call(
            "samd51_uf2",
            _channel_arg(channel),
            what=f"samd51_uf2({channel})",
        )

    async def bootsel_entry(
        self,
        *,
        power_channel: int,
        bootsel_channel: int,
        inverted: bool = False,
        off_s: float = 1.0,
        settle_s: float = 1.5,
    ) -> None:
        """Cold-boot an RP2040/RP2350 into its BOOTSEL ROM.

        Holds the BOOTSEL press solenoid (bank B, ``bootsel_channel``),
        power-cycles the DUT's bank-A ``power_channel`` so the chip boots with
        BOOTSEL held, then releases the press. ``inverted`` handles attachments
        whose press actuates on OFF (hold==off / release==on). The release runs
        in a ``finally`` so a failed power-cycle never leaves the button held.

        Shared by the web BOOTSEL route and the ``enter_bootsel`` bench stage —
        this is the single place the hold/cycle/release choreography lives.
        """
        self._refuse_feed(power_channel, "bootsel_entry power-cycle")
        hold = self.port_off if inverted else self.port_on
        release = self.port_on if inverted else self.port_off
        await hold(bootsel_channel)  # hold BOOTSEL
        try:
            # cold boot with it held
            await self.power_cycle(power_channel, off_s=off_s, settle_s=settle_s)
        finally:
            await release(bootsel_channel)  # release BOOTSEL

    async def power_cycle(
        self,
        channel: int,
        *,
        off_s: float = 1.0,
        settle_s: float = 0.0,
        post_off_s: float = 0.0,
    ) -> None:
        """Convenience: ``port_off`` then ``port_on`` (with optional settle).

        ``post_off_s`` waits after the OFF press for the port to depower before
        powering back on (a true cold boot); ``settle_s`` waits after ON for the
        device to come up. ``UsbFingerprintAdapter`` does this manually today;
        the helper exists so test scripts and the manual-reset UI endpoint can
        call it.
        """
        import asyncio

        self._refuse_feed(channel, "power_cycle")
        await self.port_off(channel, hold_s=off_s, post_off_s=post_off_s)
        if settle_s > 0:
            await asyncio.sleep(settle_s)
        await self.port_on(channel)


async def host_hub_feed_channels(db_path: str | None, host_id: str | None) -> frozenset[int]:
    """The host's ``hub_feed_channels`` from the DB (empty when unknown).

    Read here rather than through :mod:`hil_controller.host_recovery` so the
    adapter module has no heavy imports. An old DB without the column, or an
    unknown host, reads as "no feeds".
    """
    if not db_path or not host_id:
        return frozenset()
    from hil_controller.db.connection import get_db

    try:
        async with get_db(db_path) as db:
            cur = await db.execute(
                "SELECT hub_feed_channels_json FROM hosts WHERE id=?", (host_id,)
            )
            row = await cur.fetchone()
    except Exception:  # noqa: BLE001 — an old DB without the column
        return frozenset()
    if row is None:
        return frozenset()
    return frozenset(int(c) for c in json.loads(row["hub_feed_channels_json"] or "[]"))


async def solenoid_hub_for_host(
    db_path: str | None, host_id: str | None, *, transport: Any, **kwargs: Any
) -> SolenoidHubAdapter:
    """A :class:`SolenoidHubAdapter` for *host_id* with its hub feeds loaded from the DB."""
    feeds = await host_hub_feed_channels(db_path, host_id)
    return SolenoidHubAdapter(transport=transport, hub_feed_channels=feeds, **kwargs)
