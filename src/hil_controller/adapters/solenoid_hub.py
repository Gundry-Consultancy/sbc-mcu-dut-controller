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
    async def port_off(channel, *, hold_s=None)   # host off_hold_s, default 3.0
    async def samd51_uf2(channel)       # double-tap timings

**Button model.** Each bank-A solenoid presses a hub port's soft power button:
a *short* press turns the port ON (idempotent), a *long* press turns it OFF.
ON is one short press. OFF first normalises the latch to the known-ON state
with ``normalise_presses`` short presses (default 2, ``normalise_gap_s`` 3 s
apart), waits ``pre_off_wait_s`` (default 3 s), then sends ONE isolated long
press of ``off_hold_s`` (default 3.0 s). Every press is a CLI ``port_on <ch>
--on-duration <s>`` (one plain HIGH pulse), so the sequence works with every
deployed CLI; the CLI's own ``port_off`` always sends a leading short press
0.5 s before the hold and is no longer used for bank A. The timings are per
host (topology ``solenoid_timing``, see :class:`SolenoidTiming`).

Bank B (8..15, BOOTSEL presses) keeps the legacy CLI ``port_off`` hold/release
behaviour unchanged.

A power cycle can verify the OFF (``present=``): see
:mod:`hil_controller.adapters.power_verify`.

Channel numbering matches ``device.solenoid_channel`` from topology YAML
(0..7). All eight channels are operational per OQ9 stakeholder
directive — the adapter does not gate writes on a per-channel "known
good" flag.

**Hub-feed guard.** A host's ``hub_feed_channels`` (topology; rpi-hil003 ch0
powers a whole cascaded hub) are never cut. Pass them as
``hub_feed_channels=`` and the adapter itself refuses ``port_off`` /
``power_cycle`` / ``samd51_uf2`` / ``bootsel_entry`` on them
(:class:`HubFeedChannelError`), and ``all_off`` presses OFF only on the other
bank-A channels (it never uses the CLI's blanket ``all_off``). The guard lives here,
not at the call sites, so every route (web buttons, stages, recovery, learn-usb)
gets it. ``port_on`` stays allowed: an ON pulse never cuts power (a short press
does not toggle the latch). :func:`solenoid_hub_for_host` builds the adapter
with the host's feeds loaded from the DB.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, fields
from typing import Any

from hil_controller.adapters.power_verify import (
    PowerOffIneffectiveError,
    PresenceFn,
    await_absent,
    power_off_ineffective_message,
)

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

async def _sleep(seconds: float) -> None:
    """Gap between presses. A module-level seam so tests can skip the real
    multi-second waits (``tests/conftest.py`` stubs it) without touching
    :func:`asyncio.sleep` globally."""
    await asyncio.sleep(seconds)


#: The CLI's ``port_on`` default pulse (seconds); omitted from argv when used.
CLI_DEFAULT_ON_S = 0.2


@dataclass(frozen=True)
class SolenoidTiming:
    """Per-host solenoid press timings (topology host ``solenoid_timing``).

    - ``on_press_s``: a short (ON) press.
    - ``normalise_presses`` / ``normalise_gap_s``: short ON presses sent before an
      OFF so the latch starts from the known-ON state (0 disables).
    - ``pre_off_wait_s``: wait after the last normalising press, before the long
      press (keep it >= 3 s so the hub never reads the two as one gesture).
    - ``off_hold_s``: the single isolated long (OFF) press. 3.0 s until the hold
      is calibrated on real hardware.
    """

    on_press_s: float = CLI_DEFAULT_ON_S
    normalise_presses: int = 2
    normalise_gap_s: float = 3.0
    pre_off_wait_s: float = 3.0
    off_hold_s: float = 3.0

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> SolenoidTiming:
        """Build from a topology/DB mapping; unknown keys raise, missing keep defaults."""
        if not raw:
            return cls()
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ValueError(
                f"solenoid_timing: unknown key(s) {unknown} (known: {sorted(known)})"
            )
        kw: dict[str, Any] = {}
        for name, value in raw.items():
            if name == "normalise_presses":
                n = int(value)
                if n < 0:
                    raise ValueError("solenoid_timing.normalise_presses must be >= 0")
                kw[name] = n
            else:
                v = float(value)
                if v < 0 or (name in ("on_press_s", "off_hold_s") and v <= 0):
                    raise ValueError(f"solenoid_timing.{name} must be > 0 (got {value!r})")
                kw[name] = v
        return cls(**kw)

    @classmethod
    def from_json(cls, text: str | None) -> SolenoidTiming:
        """Parse the DB column (``hosts.solenoid_timing_json``); NULL/empty = defaults."""
        if not text:
            return cls()
        return cls.from_mapping(json.loads(text))

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def off_sequence_s(self) -> float:
        """Approximate wall time of one OFF sequence (excluding CLI start-up)."""
        n = self.normalise_presses
        if n <= 0:
            return self.off_hold_s
        return (
            n * self.on_press_s
            + (n - 1) * self.normalise_gap_s
            + self.pre_off_wait_s
            + self.off_hold_s
        )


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
        timing: SolenoidTiming | Mapping[str, Any] | None = None,
    ) -> None:
        self.transport = transport
        self.cli_path = cli_path
        self.python = python
        self._sudo = sudo
        #: Channels that power a whole hub: never switched OFF by this adapter.
        self.hub_feed_channels: frozenset[int] = frozenset(int(c) for c in hub_feed_channels)
        #: Press timings for this host (see :class:`SolenoidTiming`).
        self.timing: SolenoidTiming = (
            timing if isinstance(timing, SolenoidTiming) else SolenoidTiming.from_mapping(timing)
        )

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
        """Send the OFF sequence to every bank-A hub port except hub feeds.

        Round-robin, one CLI call at a time (the MCP23017 writes are
        read-modify-write, so presses are never sent concurrently): every
        channel gets its normalising ON presses, then after ``pre_off_wait_s``
        each gets its single long OFF press in turn. Hub-feed channels are left
        as found. Returns the channels switched off.
        """
        switched = [c for c in POWER_CHANNELS if c not in self.hub_feed_channels]
        if self.hub_feed_channels:
            log.warning(
                "solenoid all_off: skipping hub-feed channel(s) %s",
                sorted(self.hub_feed_channels),
            )
        t = self.timing
        for i in range(t.normalise_presses):
            if i:
                await _sleep(t.normalise_gap_s)
            for ch in switched:
                await self.port_on(ch)
        if t.normalise_presses > 0:
            await _sleep(t.pre_off_wait_s)
        for ch in switched:
            await self._long_press(ch, t.off_hold_s)
        return switched

    async def port_on(self, channel: int) -> None:
        """One short press: brings the hub port up (idempotent when already ON)."""
        args = ["port_on", _channel_arg(channel)]
        if self.timing.on_press_s != CLI_DEFAULT_ON_S:
            args += ["--on-duration", str(self.timing.on_press_s)]
        await self._call(*args, what=f"port_on({channel})")

    async def _long_press(self, channel: int, hold_s: float) -> None:
        """One isolated press held ``hold_s`` (a plain HIGH pulse via CLI ``port_on``).

        The CLI's ``port_off`` is not used: it always sends a short press 0.5 s
        before the hold, which is the short-long pattern this sequence replaces.
        """
        if hold_s <= 0:
            raise SolenoidHubError(f"solenoid OFF hold must be > 0 s (got {hold_s})")
        await self._call(
            "port_on",
            _channel_arg(channel),
            "--on-duration",
            str(float(hold_s)),
            what=f"port_off({channel}) long press {hold_s}s",
        )

    async def normalise_on(self, channel: int) -> None:
        """Short ON presses (``normalise_presses``, ``normalise_gap_s`` apart).

        Puts the latch in the known-ON state before an OFF, whatever it was.
        """
        for i in range(self.timing.normalise_presses):
            if i:
                await _sleep(self.timing.normalise_gap_s)
            await self.port_on(channel)

    async def port_off(
        self,
        channel: int,
        *,
        hold_s: float | None = None,
        post_off_s: float = 0.0,
    ) -> None:
        """Switch a hub port OFF: normalise ON, wait, then ONE isolated long press.

        Bank A (0..7): ``normalise_presses`` short ON presses ``normalise_gap_s``
        apart, ``pre_off_wait_s``, then one long press of ``hold_s`` (default:
        the host's ``off_hold_s``, 3.0 s). ``post_off_s`` adds a settle after the
        long press so the port fully depowers (capacitors discharge) before it is
        treated as off. This only *sends* the OFF: :meth:`power_cycle` with
        ``present=`` verifies that it took effect.

        Bank B (8..15, BOOTSEL presses) keeps the legacy CLI ``port_off`` release
        (pressed twice, 120 ms apart, hold 1.0 s unless ``hold_s`` is given).
        """
        self._refuse_feed(channel, "port_off")
        if int(channel) not in POWER_CHANNELS:
            await self._legacy_port_off(
                channel, hold_s=1.0 if hold_s is None else hold_s, post_off_s=post_off_s
            )
            return
        hold = self.timing.off_hold_s if hold_s is None else float(hold_s)
        _channel_arg(channel)  # validate before any press
        await self.normalise_on(channel)
        if self.timing.normalise_presses > 0:
            await _sleep(self.timing.pre_off_wait_s)
        await self._long_press(channel, hold)
        if post_off_s > 0:
            await _sleep(post_off_s)

    async def _legacy_port_off(
        self,
        channel: int,
        *,
        hold_s: float,
        post_off_s: float,
        presses: int = 2,
        gap_s: float = 0.12,
    ) -> None:
        """The pre-2026-12 CLI ``port_off`` double press, kept for bank B only."""
        for i in range(presses):
            if i:
                await _sleep(gap_s)
            args = ["port_off", _channel_arg(channel), "--off-duration", str(hold_s)]
            if post_off_s > 0 and i == presses - 1:
                args += ["--post-off-s", str(post_off_s)]
            await self._call(*args, what=f"port_off({channel}) press {i + 1}/{presses}")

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
        off_s: float | None = None,
        settle_s: float = 1.5,
        **verify: Any,
    ) -> None:
        """Cold-boot an RP2040/RP2350 into its BOOTSEL ROM.

        Holds the BOOTSEL press solenoid (bank B, ``bootsel_channel``),
        power-cycles the DUT's bank-A ``power_channel`` so the chip boots with
        BOOTSEL held, then releases the press. ``inverted`` handles attachments
        whose press actuates on OFF (hold==off / release==on). The release runs
        in a ``finally`` so a failed power-cycle never leaves the button held.

        Shared by the web BOOTSEL route and the ``enter_bootsel`` bench stage —
        this is the single place the hold/cycle/release choreography lives.
        ``verify`` (``present``, ``require_power_drop``, ``device``,
        ``disappear_timeout_s``) goes to :meth:`power_cycle`, so an OFF that
        leaves the DUT up fails here too (BOOTSEL still released).
        """
        self._refuse_feed(power_channel, "bootsel_entry power-cycle")
        hold = self.port_off if inverted else self.port_on
        release = self.port_on if inverted else self.port_off
        await hold(bootsel_channel)  # hold BOOTSEL
        try:
            # cold boot with it held
            await self.power_cycle(power_channel, off_s=off_s, settle_s=settle_s, **verify)
        finally:
            await release(bootsel_channel)  # release BOOTSEL

    async def power_cycle(
        self,
        channel: int,
        *,
        off_s: float | None = None,
        settle_s: float = 0.0,
        post_off_s: float = 0.0,
        present: PresenceFn | None = None,
        disappear_timeout_s: float = 10.0,
        require_power_drop: bool = True,
        device: str | None = None,
        poll_s: float = 0.5,
        was_present: bool | None = None,
    ) -> bool | None:
        """``port_off`` then ``port_on`` (with optional settle), optionally verified.

        ``off_s`` is the long-press hold (default: the host's ``off_hold_s``);
        ``post_off_s`` waits after the OFF for the port to depower (a true cold
        boot); ``settle_s`` waits before the ON.

        With ``present`` (an async "is the DUT enumerated?" probe) the OFF is
        verified: a DUT that was present before and is still present
        ``disappear_timeout_s`` after the OFF means the OFF had no effect. The
        port is pressed back ON (the known state) and
        :class:`~hil_controller.adapters.power_verify.PowerOffIneffectiveError`
        is raised, or only logged when ``require_power_drop`` is False.

        ``was_present`` passes a pre-OFF presence the caller already observed
        (skips the adapter's own pre-check).

        Returns True when the OFF was verified, False when it was not (and not
        required), None when nothing could be checked (no probe, or the DUT was
        already absent).
        """
        self._refuse_feed(channel, "power_cycle")
        if present is not None and was_present is None:
            was_present = False
            try:
                was_present = bool(await present())
            except Exception:  # noqa: BLE001 — unknown pre-state: cannot verify
                log.warning("power_cycle ch %s: presence probe failed before OFF", channel)
        await self.port_off(channel, hold_s=off_s, post_off_s=post_off_s)
        verified: bool | None = None
        if present is not None and was_present:
            verified = await await_absent(present, timeout_s=disappear_timeout_s, poll_s=poll_s)
            if not verified:
                label = device or f"the DUT on ch {channel}"
                backend = f"solenoid ch {channel}"
                await self.port_on(channel)  # back to the known-ON state
                if require_power_drop:
                    raise PowerOffIneffectiveError(
                        device=label, backend=backend, timeout_s=disappear_timeout_s
                    )
                log.warning(
                    "%s (require_power_drop=false: continuing)",
                    power_off_ineffective_message(label, backend, disappear_timeout_s),
                )
                return False
        if settle_s > 0:
            await _sleep(settle_s)
        await self.port_on(channel)
        return verified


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


async def host_solenoid_timing(db_path: str | None, host_id: str | None) -> SolenoidTiming:
    """The host's solenoid press timings from the DB (defaults when unknown).

    An old DB without ``hosts.solenoid_timing_json``, an unknown host, NULL, or
    an unparseable value (logged) all read as the defaults.
    """
    if not db_path or not host_id:
        return SolenoidTiming()
    from hil_controller.db.connection import get_db

    try:
        async with get_db(db_path) as db:
            cur = await db.execute(
                "SELECT solenoid_timing_json FROM hosts WHERE id=?", (host_id,)
            )
            row = await cur.fetchone()
    except Exception:  # noqa: BLE001 — an old DB without the column
        return SolenoidTiming()
    if row is None:
        return SolenoidTiming()
    try:
        return SolenoidTiming.from_json(row["solenoid_timing_json"])
    except (ValueError, TypeError) as exc:
        log.warning("host %s: bad solenoid_timing (%s); using defaults", host_id, exc)
        return SolenoidTiming()


async def solenoid_hub_for_host(
    db_path: str | None, host_id: str | None, *, transport: Any, **kwargs: Any
) -> SolenoidHubAdapter:
    """A :class:`SolenoidHubAdapter` for *host_id* with its hub feeds and press
    timings loaded from the DB."""
    feeds = await host_hub_feed_channels(db_path, host_id)
    kwargs.setdefault("timing", await host_solenoid_timing(db_path, host_id))
    return SolenoidHubAdapter(transport=transport, hub_feed_channels=feeds, **kwargs)
