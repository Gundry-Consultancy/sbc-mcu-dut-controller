"""SolenoidHubAdapter — async facade over the MCP23017 hub-control helper.

The Adafruit 8-channel solenoid driver (product #6318) at I²C ``0x20`` on
``rpi-displays`` powers each USB hub port's soft-latching button. The
synchronous driver lives in ``vendor/hil-detection/usb_hub.py``; this
adapter calls a small CLI wrapper around it (``solenoid_hub_cli.py``
deployed to ``/opt/hil/`` on the bench) over a :class:`HostTransport`.

Public surface (the ``hub`` provider slot of :class:`UsbFingerprintAdapter`
uses ``port_on`` / ``port_off``)::

    async def port_on(channel)
    async def port_off(channel, *, hold_s=None)          # host off_hold_s, default 3.0
    async def port_off_verified(channel, *, present=...)  # OFF that must drop the DUT
    async def power_cycle(channel, *, present=None, ...)
    async def all_off(*, skip=..., presence=...)          # manual web button only
    async def samd51_uf2(channel)                         # double-tap timings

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

A stage ``off_s`` may lengthen the hold but never shorten it below the host's
``off_hold_s``. Bank B (8..15, BOOTSEL presses) keeps the legacy CLI
``port_off`` hold/release behaviour and the CLI's default ON pulse.

An OFF can be verified (``present=``): presence is sampled after the
normalising presses, then the DUT must stay continuously gone (see
:mod:`hil_controller.adapters.power_verify`). An OFF that did not take is
followed by two short ON presses (back to the known state).

**all_off** is a manual bulk action (the web "All OFF" button; nothing
automatic calls it). It sends only the long OFF press per channel, no
normalising ON, skips hub feeds and any channel the caller marks (devices on a
protected USB path), and reports per channel whether the OFF was verified.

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
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, fields
from typing import Any

from hil_controller.adapters.power_verify import (
    ABSENT_CONFIRM_S,
    POWER_CONTROL_INEFFECTIVE,
    PRESENCE_SAMPLE_S,
    PowerOffIneffectiveError,
    PresenceFn,
    await_absent,
    presence_during,
    restore_after_ineffective,
    still_absent,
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

#: Short presses that put a port back ON after an OFF that did not take.
RESTORE_PRESSES = 2


@dataclass(frozen=True)
class ChannelOffResult:
    """One channel's outcome in :meth:`SolenoidHubAdapter.all_off`.

    ``status``: ``verified`` (its device left the bus and stayed gone),
    ``not_verified`` (its device is still enumerated: the OFF had no effect),
    ``unverified`` (OFF sent, but the device was absent or unknown before it),
    ``no_device`` (OFF sent, nothing to watch), ``skipped`` (not pressed: hub
    feed or protected), ``failed`` (the press itself failed).
    """

    channel: int
    status: str
    detail: str = ""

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

    async def all_off(
        self,
        *,
        skip: Mapping[int, str] | None = None,
        presence: Mapping[int, PresenceFn] | None = None,
        disappear_timeout_s: float = 10.0,
        absent_confirm_s: float = ABSENT_CONFIRM_S,
        poll_s: float = 0.5,
    ) -> list[ChannelOffResult]:
        """Manual bulk OFF: ONE long press per bank-A channel, nothing else.

        Only the web "All OFF" button calls this; nothing automatic does. No
        normalising ON presses (they would power up every port that was
        deliberately off, all at once, and on a host whose OFF does not work
        leave everything ON). Channels go one at a time (the MCP23017 writes are
        read-modify-write). Hub-feed channels and the channels in ``skip``
        (``{channel: reason}``, e.g. a device on a protected USB path) are not
        touched.

        ``presence`` maps a channel to its device's presence probe: the
        channel's result is ``verified`` only when the device was there before
        the press and then stayed gone for ``absent_confirm_s``. Nothing is
        pressed back ON when it did not drop (the caller asked for OFF).
        """
        skip = dict(skip or {})
        presence = dict(presence or {})
        results: list[ChannelOffResult] = []
        todo: list[int] = []
        for ch in POWER_CHANNELS:
            if ch in self.hub_feed_channels:
                results.append(
                    ChannelOffResult(ch, "skipped", "hub feed: powers a whole hub, left as found")
                )
            elif ch in skip:
                results.append(ChannelOffResult(ch, "skipped", skip[ch]))
            else:
                todo.append(ch)
        if self.hub_feed_channels:
            log.warning(
                "solenoid all_off: skipping hub-feed channel(s) %s",
                sorted(self.hub_feed_channels),
            )
        # Who is there before the OFF (concurrent reads; the presses stay serial).
        probed = [ch for ch in todo if ch in presence]
        before = dict(
            zip(
                probed,
                await asyncio.gather(
                    *(
                        presence_during(presence[ch], window_s=PRESENCE_SAMPLE_S, poll_s=poll_s)
                        for ch in probed
                    )
                ),
                strict=True,
            )
        )
        pressed: list[int] = []
        failed: dict[int, str] = {}
        for ch in todo:
            try:
                await self._long_press(ch, self.timing.off_hold_s)
                pressed.append(ch)
            except SolenoidHubError as exc:
                failed[ch] = str(exc)

        async def _verify(ch: int) -> ChannelOffResult:
            if ch in failed:
                return ChannelOffResult(ch, "failed", failed[ch])
            if ch not in presence:
                return ChannelOffResult(ch, "no_device", "OFF sent; no device to watch")
            was = before.get(ch)
            if was is None:
                return ChannelOffResult(
                    ch, "unverified", "OFF sent; presence unknown before it (check failed)"
                )
            if not was:
                return ChannelOffResult(
                    ch, "unverified", "OFF sent; device was not enumerated before it"
                )
            if await await_absent(
                presence[ch],
                timeout_s=disappear_timeout_s,
                poll_s=poll_s,
                confirm_s=absent_confirm_s,
            ):
                return ChannelOffResult(ch, "verified", "device left the bus")
            return ChannelOffResult(
                ch,
                "not_verified",
                f"device still enumerated {disappear_timeout_s:.0f}s after the OFF "
                f"({POWER_CONTROL_INEFFECTIVE}); port left as is",
            )

        results.extend(await asyncio.gather(*(_verify(ch) for ch in todo)))
        return sorted(results, key=lambda r: r.channel)

    async def port_on(self, channel: int) -> None:
        """One short press: brings the hub port up (idempotent when already ON).

        The host's ``on_press_s`` applies to the bank-A power latches only; a
        bank-B (BOOTSEL) press keeps the CLI default pulse.
        """
        args = ["port_on", _channel_arg(channel)]
        if int(channel) in POWER_CHANNELS and self.timing.on_press_s != CLI_DEFAULT_ON_S:
            args += ["--on-duration", str(self.timing.on_press_s)]
        await self._call(*args, what=f"port_on({channel})")

    async def restore_on(self, channel: int) -> None:
        """Back to the known-ON state after an OFF that did not take: two short
        presses (``normalise_gap_s`` apart), whatever ``normalise_presses`` is."""
        for i in range(RESTORE_PRESSES):
            if i:
                await _sleep(self.timing.normalise_gap_s)
            await self.port_on(channel)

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

    def off_hold(self, hold_s: float | None) -> float:
        """The long-press hold for an OFF: the host's ``off_hold_s`` is the minimum.

        A caller's ``hold_s`` (a stage ``off_s``) may lengthen it, never shorten
        it: a hold below the host's calibrated value is raised to it (logged).
        """
        host = self.timing.off_hold_s
        if hold_s is None:
            return host
        hold = float(hold_s)
        if hold < host:
            log.warning(
                "solenoid OFF hold %.1fs is below this host's off_hold_s %.1fs; using %.1fs",
                hold,
                host,
                host,
            )
            return host
        return hold

    async def normalise_on(self, channel: int) -> None:
        """Short ON presses (``normalise_presses``, ``normalise_gap_s`` apart).

        Puts the latch in the known-ON state before an OFF, whatever it was.
        """
        for i in range(self.timing.normalise_presses):
            if i:
                await _sleep(self.timing.normalise_gap_s)
            await self.port_on(channel)

    async def _send_off(
        self,
        channel: int,
        *,
        hold_s: float | None,
        post_off_s: float,
        present: PresenceFn | None = None,
        poll_s: float = 0.5,
    ) -> bool | None:
        """Bank-A OFF: normalise ON, wait, ONE long press, optional settle.

        With ``present`` the DUT's presence is sampled during the pre-OFF wait,
        AFTER the normalising presses (a port that was off is now on, a board
        mid-reset gets a few seconds to show up). Returns that sample (None =
        not sampled / unknown).
        """
        hold = self.off_hold(hold_s)
        _channel_arg(channel)  # validate before any press
        await self.normalise_on(channel)
        pre = self.timing.pre_off_wait_s if self.timing.normalise_presses > 0 else 0.0
        was: bool | None = None
        if present is not None:
            was = await presence_during(
                present, window_s=max(pre, PRESENCE_SAMPLE_S), poll_s=poll_s
            )
        elif pre > 0:
            await _sleep(pre)
        await self._long_press(channel, hold)
        if post_off_s > 0:
            await _sleep(post_off_s)
        return was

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
        the host's ``off_hold_s``, 3.0 s; a shorter ``hold_s`` is raised to it).
        ``post_off_s`` adds a settle after the long press so the port fully
        depowers (capacitors discharge) before it is treated as off. This only
        *sends* the OFF: :meth:`port_off_verified` / :meth:`power_cycle` with
        ``present=`` verify that it took effect.

        Bank B (8..15, BOOTSEL presses) keeps the legacy CLI ``port_off`` release
        (pressed twice, 120 ms apart, hold 1.0 s unless ``hold_s`` is given).
        """
        self._refuse_feed(channel, "port_off")
        if int(channel) not in POWER_CHANNELS:
            await self._legacy_port_off(
                channel, hold_s=1.0 if hold_s is None else hold_s, post_off_s=post_off_s
            )
            return
        await self._send_off(channel, hold_s=hold_s, post_off_s=post_off_s)

    async def port_off_verified(
        self,
        channel: int,
        *,
        present: PresenceFn | None,
        hold_s: float | None = None,
        post_off_s: float = 0.0,
        disappear_timeout_s: float = 10.0,
        absent_confirm_s: float = ABSENT_CONFIRM_S,
        require_power_drop: bool = True,
        device: str | None = None,
        poll_s: float = 0.5,
        on_line: Callable[[str], None] | None = None,
    ) -> bool | None:
        """:meth:`port_off`, then check the DUT actually dropped.

        Presence is sampled after the normalising ON presses, just before the
        long press. A DUT that was there must then be continuously gone for
        ``absent_confirm_s`` (starting within ``disappear_timeout_s``). If not,
        the OFF had no effect: the port is pressed back ON (two short presses)
        and :class:`PowerOffIneffectiveError` is raised. With
        ``require_power_drop=False`` that is only reported, and the port is left
        as the OFF left it.

        Returns True (verified), False (not verified, not required) or None
        (nothing to check: no probe, bank B, or the DUT was absent / unknown
        before the OFF; reported through ``on_line``).
        """
        self._refuse_feed(channel, "port_off")
        if present is None or int(channel) not in POWER_CHANNELS:
            await self.port_off(channel, hold_s=hold_s, post_off_s=post_off_s)
            return None
        was = await self._send_off(
            channel, hold_s=hold_s, post_off_s=post_off_s, present=present, poll_s=poll_s
        )
        label = device or f"the DUT on ch {channel}"
        backend = f"solenoid ch {channel}"
        if was is None:
            _report(
                on_line,
                f"{label}: presence check failed before the OFF on {backend}; "
                "the OFF cannot be verified",
            )
            return None
        if not was:
            _report(
                on_line,
                f"{label} absent before the OFF on {backend}; the OFF cannot be verified",
            )
            return None
        if await await_absent(
            present, timeout_s=disappear_timeout_s, poll_s=poll_s, confirm_s=absent_confirm_s
        ):
            return True
        err = PowerOffIneffectiveError(
            device=label, backend=backend, timeout_s=disappear_timeout_s
        )
        if require_power_drop:
            await restore_after_ineffective(lambda: self.restore_on(channel), err)
            raise err
        _report(
            on_line,
            f"WARNING: {label} still enumerated {disappear_timeout_s:.0f}s after the OFF on "
            f"{backend} ({POWER_CONTROL_INEFFECTIVE}; require_power_drop=false: continuing)",
        )
        return False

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
    ) -> bool | None:
        """Cold-boot an RP2040/RP2350 into its BOOTSEL ROM.

        Holds the BOOTSEL press solenoid (bank B, ``bootsel_channel``),
        power-cycles the DUT's bank-A ``power_channel`` so the chip boots with
        BOOTSEL held, then releases the press. ``inverted`` handles attachments
        whose press actuates on OFF (hold==off / release==on). The release runs
        in a ``finally`` so a failed power-cycle never leaves the button held.

        Shared by the web BOOTSEL route and the ``enter_bootsel`` bench stage —
        this is the single place the hold/cycle/release choreography lives.
        ``verify`` (``present``, ``require_power_drop``, ``device``,
        ``disappear_timeout_s``, ``absent_confirm_s``, ``on_line``) goes to
        :meth:`power_cycle`, so an OFF that leaves the DUT up fails here too
        (BOOTSEL still released). Returns :meth:`power_cycle`'s result.
        """
        self._refuse_feed(power_channel, "bootsel_entry power-cycle")
        hold = self.port_off if inverted else self.port_on
        release = self.port_on if inverted else self.port_off
        await hold(bootsel_channel)  # hold BOOTSEL
        try:
            # cold boot with it held
            return await self.power_cycle(
                power_channel, off_s=off_s, settle_s=settle_s, **verify
            )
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
        absent_confirm_s: float = ABSENT_CONFIRM_S,
        require_power_drop: bool = True,
        device: str | None = None,
        poll_s: float = 0.5,
        on_line: Callable[[str], None] | None = None,
    ) -> bool | None:
        """OFF then ON (with optional settle), optionally verified.

        ``off_s`` is the long-press hold (default: the host's ``off_hold_s``,
        which is also its minimum); ``post_off_s`` waits after the OFF for the
        port to depower (a true cold boot); ``settle_s`` waits before the ON.

        With ``present`` (an async "is the DUT enumerated?" probe) the OFF is
        verified as in :meth:`port_off_verified` (sustained absence), and the
        DUT must still be absent right before the ON press: back on the bus
        while its port is off means the OFF did not hold. Either miss presses
        the port back ON and raises
        :class:`~hil_controller.adapters.power_verify.PowerOffIneffectiveError`,
        or (``require_power_drop=False``) is only reported and the cycle goes on.

        Returns True when the OFF was verified, False when it was not (and not
        required), None when nothing could be checked (no probe, or the DUT was
        absent / unknown before the OFF).
        """
        self._refuse_feed(channel, "power_cycle")
        try:
            verified = await self.port_off_verified(
                channel,
                present=present,
                hold_s=off_s,
                post_off_s=post_off_s,
                disappear_timeout_s=disappear_timeout_s,
                absent_confirm_s=absent_confirm_s,
                require_power_drop=require_power_drop,
                device=device,
                poll_s=poll_s,
                on_line=on_line,
            )
        except PowerOffIneffectiveError:
            raise
        except SolenoidHubError:
            # A press failed mid-sequence: the port state is unknown. One
            # best-effort ON (a short press never cuts power), then report.
            if int(channel) in POWER_CHANNELS:
                try:
                    await self.port_on(channel)
                except SolenoidHubError as exc:
                    log.warning("power_cycle ch %s: best-effort ON failed: %s", channel, exc)
            raise
        if settle_s > 0:
            await _sleep(settle_s)
        if verified and present is not None and not await still_absent(present):
            label = device or f"the DUT on ch {channel}"
            err = PowerOffIneffectiveError(
                device=label,
                backend=f"solenoid ch {channel}",
                timeout_s=disappear_timeout_s,
                detail="device back on the bus before the ON press, with its port still off",
            )
            if require_power_drop:
                await restore_after_ineffective(lambda: self.restore_on(channel), err)
                raise err
            _report(on_line, f"WARNING: {err} (require_power_drop=false: continuing)")
            verified = False
        await self.port_on(channel)
        return verified


def _report(on_line: Callable[[str], None] | None, msg: str) -> None:
    """A verification note: to the caller's job log when given, and the logger."""
    log.warning("%s", msg)
    if on_line is not None:
        on_line(msg)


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
