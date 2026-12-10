"""Bench test access point: a hostapd AP on a spare bench Pi (issue #24).

Firmware network code needs an AP whose SSID is **hidden** and whose channel
(including 12 / 13) and regulatory country can change per job: WipperSnapper's
hidden-network support (Adafruit_Wippersnapper_Arduino#1064 / #1065) and
channel 12-13 behaviour (ESP-IDF defaults to channels 1-11) can't be tested on
the visible ``free4all`` network.

Model: the AP Pi runs its **default** AP as the systemd ``hostapd`` service
(``/etc/hostapd/hostapd.conf``, plus dnsmasq for DHCP on the same interface).
For a job, :func:`start_test_ap` stops that service and starts a transient
hostapd with the job's settings (written to ``/run/hil-wifi-ap/``);
:func:`restore_default_ap` kills the transient one and starts the service
again, so the AP always returns to its default afterwards. DHCP is untouched.

The SSID and passphrase come from the job's ``secrets`` (``WIFI_SSID`` /
``WIFI_PASSWORD``), so the DUT's ``secrets.json`` and the AP always agree and
the passphrase never appears in a command line (the config goes over stdin).
Setup of the AP Pi itself is in ``docs/wifi-test-ap.md``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

#: Where the transient config and pid file live on the AP host.
RUN_DIR = "/run/hil-wifi-ap"
CONF_PATH = f"{RUN_DIR}/hostapd.conf"
PID_PATH = f"{RUN_DIR}/hostapd.pid"
#: The systemd unit that runs the default AP.
DEFAULT_SERVICE = "hostapd"

#: Every root command the adapter runs, as exact argv (absolute paths, so the
#: sudoers entries in docs/wifi-test-ap.md match them literally). No shell.
#: The directory is created 0700 and the config installed 0600 from stdin, so
#: the passphrase is never readable by another user, not even briefly.
CMD_MKDIR = ["sudo", "-n", "/usr/bin/install", "-d", "-m", "700", RUN_DIR]
CMD_WRITE_CONF = ["sudo", "-n", "/usr/bin/install", "-m", "600", "/dev/stdin", CONF_PATH]
CMD_STOP_DEFAULT = ["sudo", "-n", "/usr/bin/systemctl", "stop", DEFAULT_SERVICE]
CMD_START_TEST = ["sudo", "-n", "/usr/sbin/hostapd", "-B", "-P", PID_PATH, CONF_PATH]
CMD_KILL_TEST = ["sudo", "-n", "/usr/bin/pkill", "-F", PID_PATH]
CMD_CLEAN = ["sudo", "-n", "/usr/bin/rm", "-f", PID_PATH, CONF_PATH]
CMD_START_DEFAULT = ["sudo", "-n", "/usr/bin/systemctl", "start", DEFAULT_SERVICE]
#: For the setup doc / tests: the sudoers command list, in run order.
SUDO_COMMANDS = [
    CMD_MKDIR, CMD_WRITE_CONF, CMD_STOP_DEFAULT, CMD_START_TEST,
    CMD_KILL_TEST, CMD_CLEAN, CMD_START_DEFAULT,
]

_COUNTRY = re.compile(r"[A-Z]{2}")
_IFACE = re.compile(r"[A-Za-z0-9_.-]{1,15}")
#: 2.4 GHz channels; 12-13 need a country that allows them, 14 is JP 802.11b only.
_CHANNELS_24 = range(1, 15)
#: Common 5 GHz channels (no DFS): 36-48 and 149-165.
_CHANNELS_5 = (36, 40, 44, 48, 149, 153, 157, 161, 165)


class WifiApError(ValueError):
    """A test-AP setting is invalid or the AP host refused it."""


@dataclass(frozen=True)
class ApConfig:
    """One job's AP settings. ``passphrase`` empty = an open network."""

    ssid: str
    passphrase: str = ""
    channel: int = 6
    country: str = "GB"
    hidden: bool = True
    interface: str = "wlan0"

    def __post_init__(self) -> None:
        if not self.ssid or len(self.ssid.encode("utf-8")) > 32:
            raise WifiApError("wifi_ap: SSID must be 1-32 bytes")
        if any(c in self.ssid for c in "\r\n\0"):
            raise WifiApError("wifi_ap: SSID must not contain line breaks")
        if self.passphrase and not 8 <= len(self.passphrase) <= 63:
            raise WifiApError("wifi_ap: WPA2 passphrase must be 8-63 characters")
        if any(c in self.passphrase for c in "\r\n\0"):
            raise WifiApError("wifi_ap: passphrase must not contain line breaks")
        if self.channel not in _CHANNELS_24 and self.channel not in _CHANNELS_5:
            raise WifiApError(
                f"wifi_ap: channel {self.channel} not supported (1-14, or 5 GHz "
                f"{', '.join(map(str, _CHANNELS_5))})"
            )
        if not _COUNTRY.fullmatch(self.country):
            raise WifiApError("wifi_ap: country must be a two-letter ISO code, e.g. GB")
        if self.channel == 14 and self.country != "JP":
            raise WifiApError("wifi_ap: channel 14 is only allowed with country JP")
        if not _IFACE.fullmatch(self.interface):
            raise WifiApError("wifi_ap: bad interface name")

    @property
    def hw_mode(self) -> str:
        if self.channel == 14:
            return "b"
        return "g" if self.channel in _CHANNELS_24 else "a"


def config_from_stage(stage: dict[str, Any], secrets: dict[str, str]) -> ApConfig:
    """Build the AP settings from a ``wifi_ap`` stage + the job's secrets.

    Stage keys: ``hidden`` (default true), ``channel`` (default 6), ``country``
    (default GB), ``interface`` (default wlan0). ``ssid`` / ``passphrase`` may be
    given on the stage only to override the secrets (tests of a mismatch).
    """
    ssid = str(stage.get("ssid") or secrets.get("WIFI_SSID") or "")
    passphrase = str(stage.get("passphrase") or secrets.get("WIFI_PASSWORD") or "")
    channel = stage.get("channel", 6)
    if isinstance(channel, bool) or not isinstance(channel, int):
        raise WifiApError("wifi_ap: channel must be an integer")
    hidden = stage.get("hidden", True)
    if not isinstance(hidden, bool):
        raise WifiApError("wifi_ap: hidden must be true or false")
    return ApConfig(
        ssid=ssid,
        passphrase=passphrase,
        channel=channel,
        country=str(stage.get("country") or "GB").upper(),
        hidden=hidden,
        interface=str(stage.get("interface") or "wlan0"),
    )


def hostapd_conf(cfg: ApConfig) -> str:
    """The hostapd configuration for *cfg* (``ignore_broadcast_ssid=1`` when hidden)."""
    lines = [
        f"interface={cfg.interface}",
        "driver=nl80211",
        f"ssid2=\"{cfg.ssid}\"" if '"' not in cfg.ssid else f"ssid={cfg.ssid}",
        f"country_code={cfg.country}",
        "ieee80211d=1",
        f"hw_mode={cfg.hw_mode}",
        f"channel={cfg.channel}",
        f"ignore_broadcast_ssid={1 if cfg.hidden else 0}",
        "wmm_enabled=1",
        "auth_algs=1",
    ]
    if cfg.hw_mode == "a":
        lines.append("ieee80211n=1")
    if cfg.passphrase:
        lines += [
            "wpa=2",
            "wpa_key_mgmt=WPA-PSK",
            "rsn_pairwise=CCMP",
            f"wpa_passphrase={cfg.passphrase}",
        ]
    return "\n".join(lines) + "\n"


def describe(cfg: ApConfig) -> str:
    """Log-safe one-liner (never the passphrase)."""
    sec = "WPA2" if cfg.passphrase else "open"
    return (
        f"ssid={cfg.ssid!r} hidden={str(cfg.hidden).lower()} channel={cfg.channel} "
        f"country={cfg.country} hw_mode={cfg.hw_mode} security={sec} iface={cfg.interface}"
    )


async def _run(transport: Any, argv: list[str], *, stdin: bytes | None = None) -> Any:
    res = await transport.exec(argv, stdin=stdin)
    if getattr(res, "exit_status", 1) != 0:
        # stderr only: stdout of a command fed the config could carry it back.
        err = (getattr(res, "stderr", "") or "").strip() or "no stderr"
        raise WifiApError(f"wifi_ap: {' '.join(argv[:4])} failed: {err[:300]}")
    return res


async def start_test_ap(transport: Any, cfg: ApConfig) -> None:
    """Replace the default AP with *cfg* on the AP host (needs passwordless sudo)."""
    await _run(transport, CMD_MKDIR)
    try:
        await _run(transport, CMD_WRITE_CONF, stdin=hostapd_conf(cfg).encode("utf-8"))
        await _run(transport, CMD_STOP_DEFAULT)
        await _run(transport, CMD_START_TEST)
    except WifiApError:
        # Never leave the config (passphrase) behind or the default AP down.
        await restore_default_ap(transport)
        raise
    log.info("wifi_ap: test AP up: %s", describe(cfg))


async def restore_default_ap(transport: Any) -> None:
    """Stop the transient AP and start the default one again (idempotent)."""
    await transport.exec(CMD_KILL_TEST)  # fails harmlessly when nothing runs
    await transport.exec(CMD_CLEAN)
    await _run(transport, CMD_START_DEFAULT)
    log.info("wifi_ap: default AP restored")
