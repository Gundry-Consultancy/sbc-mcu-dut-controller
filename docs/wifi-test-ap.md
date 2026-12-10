# Bench Wi-Fi test AP (hidden SSID, channel 12/13)

Issue #24. Firmware network code needs an access point whose SSID is hidden
and whose channel (including 12 and 13) and regulatory country can change per
job: WipperSnapper's hidden-network support (Adafruit_Wippersnapper_Arduino
#1064 v1 / #1065 v2, for #1057) and channel 12-13 behaviour (ESP-IDF defaults
to the world-safe channels 1-11) can't be tested on the visible `free4all`
network.

Code: `src/hil_controller/adapters/wifi_ap.py` (config builder, start/restore
over the host transport). Not yet run on hardware; which Pi hosts the AP is the
user's choice.

## AP host setup (one time, by hand)

On a spare bench Pi with a Wi-Fi interface it doesn't otherwise use (`wlan0`):

1. `sudo apt install hostapd dnsmasq`.
2. A **default** AP in `/etc/hostapd/hostapd.conf` (a visible test SSID, e.g.
   channel 6), enabled as the `hostapd` service:
   `sudo systemctl unmask hostapd && sudo systemctl enable --now hostapd`.
3. A static address on `wlan0` (e.g. `192.168.50.1/24`) and dnsmasq handing
   out DHCP on it (`interface=wlan0`, `dhcp-range=192.168.50.10,192.168.50.100,12h`).
   Route or NAT to the bench LAN so the DUT reaches the controller's per-job
   protoMQ (`HIL_CONTROLLER_IP`).
4. Passwordless sudo for the controller's SSH user, limited to exactly the
   commands the adapter runs (`wifi_ap.SUDO_COMMANDS`; no shell, no wildcards).
   Edit with `sudo visudo -f /etc/sudoers.d/hil-wifi-ap`:

   ```
   Cmnd_Alias HIL_WIFI_AP = \
     /usr/bin/install -d -m 700 /run/hil-wifi-ap, \
     /usr/bin/install -m 600 /dev/stdin /run/hil-wifi-ap/hostapd.conf, \
     /usr/bin/systemctl stop hostapd, \
     /usr/sbin/hostapd -B -P /run/hil-wifi-ap/hostapd.pid /run/hil-wifi-ap/hostapd.conf, \
     /usr/bin/pkill -F /run/hil-wifi-ap/hostapd.pid, \
     /usr/bin/rm -f /run/hil-wifi-ap/hostapd.pid /run/hil-wifi-ap/hostapd.conf, \
     /usr/bin/systemctl start hostapd
   pi ALL=(root) NOPASSWD: HIL_WIFI_AP
   ```

   Check the paths with `command -v install systemctl hostapd pkill rm` on the
   AP Pi (Debian / Raspberry Pi OS have merged `/usr`).

5. Add the Pi to the topology as a host (it needs no device records).

## What a job does

The SSID and passphrase are the job's `secrets` (`WIFI_SSID` /
`WIFI_PASSWORD`), so the DUT's `secrets.json` and the AP always match and the
passphrase never appears on a command line (the config is installed from stdin,
mode 600, in a mode-700 `/run/hil-wifi-ap/`, so it is never world-readable). A
`passphrase` set on the stage itself (to test a mismatch) is NOT a secret: it
is stored with the job request, unredacted. Use a throwaway value there.

1. `start_test_ap`: write the job's hostapd config, stop the `hostapd` service,
   start a transient `hostapd -B` with `ignore_broadcast_ssid=1` (hidden),
   `channel`, `country_code` + `ieee80211d=1`. If it fails to start, the
   default AP is restored before the error is raised.
2. The job flashes / checks in as usual.
3. `restore_default_ap` (always, in teardown): kill the transient hostapd and
   start the `hostapd` service again, so the AP returns to its default.

Settings: `hidden` (default `true`), `channel` (1-14, 14 only with country
`JP`; 5 GHz 36-48 / 149-165), `country` (two-letter ISO, default `GB`),
`interface` (default `wlan0`). An empty passphrase is an open network.

For the DUT side of channel 12/13, pair it with `secrets_extra:
{"network_country": "GB"}` (#39) so the firmware's own regulatory domain
allows those channels.

## Status

- Done: the adapter (config, validation, start / restore, tests).
- Next: the `wifi_ap` firmware-bench stage (`{type: wifi_ap, host: <ap-host>,
  hidden: true, channel: 13, country: GB}`) that calls `start_test_ap` and
  registers `restore_default_ap` as job teardown. It goes into
  `adapters/bench_stages.py` once the in-flight bench-robustness PR (#57) has
  landed.
- Hardware acceptance (user-run): a job sets channel 13 / hidden, a DUT with
  matching secrets checks in, and the AP is back on its default afterwards.
