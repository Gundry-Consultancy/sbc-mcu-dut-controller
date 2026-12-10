"""Bench hidden-SSID test AP (A-7, issue #24): config + start/restore commands."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from hil_controller.adapters import wifi_ap
from hil_controller.adapters.wifi_ap import ApConfig, WifiApError

SECRETS = {"WIFI_SSID": "hil-hidden", "WIFI_PASSWORD": "changeme-please"}


def _conf(**kw: Any) -> dict[str, str]:
    text = wifi_ap.hostapd_conf(ApConfig(**{"ssid": "hil-hidden", **kw}))
    return dict(line.split("=", 1) for line in text.strip().splitlines())


def test_hidden_channel_13_config() -> None:
    cfg = wifi_ap.config_from_stage({"channel": 13, "country": "gb"}, SECRETS)
    conf = dict(line.split("=", 1) for line in wifi_ap.hostapd_conf(cfg).strip().splitlines())
    assert conf["ignore_broadcast_ssid"] == "1"
    assert conf["channel"] == "13" and conf["country_code"] == "GB"
    assert conf["hw_mode"] == "g" and conf["ieee80211d"] == "1"
    assert conf["ssid2"] == '"hil-hidden"'
    assert conf["wpa"] == "2" and conf["wpa_passphrase"] == "changeme-please"
    assert "changeme-please" not in wifi_ap.describe(cfg)


def test_visible_open_and_5ghz() -> None:
    assert _conf(hidden=False)["ignore_broadcast_ssid"] == "0"
    assert "wpa" not in _conf()
    assert _conf(channel=36)["hw_mode"] == "a"
    assert _conf(channel=14, country="JP")["hw_mode"] == "b"


@pytest.mark.parametrize(
    ("kw", "match"),
    [
        ({"ssid": ""}, "SSID must be 1-32 bytes"),
        ({"ssid": "x" * 33}, "SSID must be 1-32 bytes"),
        ({"ssid": "a\nb"}, "line breaks"),
        ({"passphrase": "short"}, "8-63"),
        ({"passphrase": "longenough\nwpa=0"}, "line breaks"),
        ({"channel": 15}, "channel 15 not supported"),
        ({"channel": 14}, "only allowed with country JP"),
        ({"country": "GBR"}, "two-letter"),
        ({"interface": "wlan0; reboot"}, "interface"),
    ],
)
def test_invalid_settings_are_refused(kw: dict[str, Any], match: str) -> None:
    with pytest.raises(WifiApError, match=match):
        ApConfig(**{"ssid": "hil-hidden", **kw})


def test_stage_types_are_checked() -> None:
    with pytest.raises(WifiApError, match="channel must be an integer"):
        wifi_ap.config_from_stage({"channel": "13"}, SECRETS)
    with pytest.raises(WifiApError, match="hidden must be true or false"):
        wifi_ap.config_from_stage({"hidden": "yes"}, SECRETS)
    with pytest.raises(WifiApError, match="SSID"):
        wifi_ap.config_from_stage({}, {})


class _Host:
    def __init__(self, fail: str = "") -> None:
        self.calls: list[tuple[str, bytes | None]] = []
        self.fail = fail

    async def exec(self, argv: list[str], *, stdin: bytes | None = None, **_: Any) -> Any:
        joined = " ".join(argv)
        self.calls.append((joined, stdin))
        bad = bool(self.fail) and self.fail in joined
        return SimpleNamespace(exit_status=1 if bad else 0, stdout="", stderr="boom" if bad else "")


async def test_start_writes_config_over_stdin_and_swaps_the_service() -> None:
    host = _Host()
    cfg = wifi_ap.config_from_stage({"channel": 13}, SECRETS)
    await wifi_ap.start_test_ap(host, cfg)
    cmds = [c for c, _ in host.calls]
    assert cmds == [
        "sudo -n /usr/bin/install -d -m 700 /run/hil-wifi-ap",
        "sudo -n /usr/bin/install -m 600 /dev/stdin /run/hil-wifi-ap/hostapd.conf",
        "sudo -n /usr/bin/systemctl stop hostapd",
        "sudo -n /usr/sbin/hostapd -B -P /run/hil-wifi-ap/hostapd.pid "
        "/run/hil-wifi-ap/hostapd.conf",
    ]
    assert b"wpa_passphrase=changeme-please" in (host.calls[1][1] or b"")
    assert not any("changeme-please" in c for c in cmds)  # never on a command line


async def test_failed_start_restores_the_default_ap() -> None:
    host = _Host(fail="hostapd -B")
    with pytest.raises(WifiApError, match="hostapd -B"):
        await wifi_ap.start_test_ap(host, ApConfig(ssid="x"))
    assert host.calls[-1][0] == "sudo -n /usr/bin/systemctl start hostapd"
    assert any("rm -f" in c and "hostapd.conf" in c for c, _ in host.calls)


async def test_restore_kills_the_transient_ap_and_starts_the_default() -> None:
    host = _Host()
    await wifi_ap.restore_default_ap(host)
    assert host.calls[0][0] == "sudo -n /usr/bin/pkill -F /run/hil-wifi-ap/hostapd.pid"
    assert host.calls[-1][0] == "sudo -n /usr/bin/systemctl start hostapd"


async def test_every_root_command_is_exact_and_shell_free() -> None:
    """Review F76-1: only fixed argv with absolute paths, no ``sh -c``, and each
    one is listed verbatim in the sudoers block of docs/wifi-test-ap.md."""
    from pathlib import Path

    host = _Host(fail="hostapd -B")
    with pytest.raises(WifiApError):
        await wifi_ap.start_test_ap(host, wifi_ap.config_from_stage({}, SECRETS))
    await wifi_ap.restore_default_ap(host)
    allowed = {" ".join(c) for c in wifi_ap.SUDO_COMMANDS}
    for cmd, _stdin in host.calls:
        assert cmd in allowed, cmd
        assert " sh " not in f" {cmd} " and "-c" not in cmd.split()
        assert cmd.split()[2].startswith("/")
    doc = (Path(__file__).resolve().parents[1] / "docs" / "wifi-test-ap.md").read_text("utf-8")
    for argv in wifi_ap.SUDO_COMMANDS:
        assert " ".join(argv[2:]) in doc
    assert "sh -c" not in doc


async def test_passphrase_never_reaches_an_error() -> None:
    """A failing write whose stdout echoes the config (as tee did) must not put
    the passphrase in the error text."""

    class _Echo(_Host):
        async def exec(self, argv, *, stdin=None, **_):
            self.calls.append((" ".join(argv), stdin))
            if "/dev/stdin" in argv:
                return SimpleNamespace(exit_status=1, stdout=(stdin or b"").decode(), stderr="")
            return SimpleNamespace(exit_status=0, stdout="", stderr="")

    host = _Echo()
    with pytest.raises(WifiApError) as err:
        await wifi_ap.start_test_ap(host, wifi_ap.config_from_stage({}, SECRETS))
    assert "changeme-please" not in str(err.value)
    assert host.calls[-1][0] == "sudo -n /usr/bin/systemctl start hostapd"
