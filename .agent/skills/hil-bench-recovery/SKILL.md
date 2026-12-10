---
name: hil-bench-recovery
description: "Diagnose and recover the HIL bench itself — device availability semantics (temporary vs permanent outages, the self-heal reconciler and its retry budget, why 'unavailable' flags can be STALE), solenoid power + BOOTSEL channel control, host-unreachable vs host-wedge classification, the presence probe's requirements, and the infra-error-vs-test-verdict discipline every CI harness must keep. Use when: /v1/targets reports devices unavailable that you believe are healthy, a job failed with a host/USB error rather than a test failure, a DUT won't enumerate, you need to power or BOOTSEL a channel by hand, or a bench host was rebooted/rewired. NOT for: authoring tests (hil-author-test), submitting jobs (hil-job-api), camera-server ops (hil-camera-proof)."
---

# hil-bench-recovery

The bench heals itself — up to a point. This skill is the map of where that
point is, and what to do on the other side of it.

## Availability model (read this before trusting `/v1/targets`)

Devices carry `status` + `unavailable_kind` (`temporary | permanent`) +
`unavailable_reason` + a retry budget. Sources:
`src/hil_controller/availability.py`, `availability_reconciler.py`,
`host_recovery.py`; docs: `docs/device-availability.md`.

- **temporary** — set automatically when a stage failure looks like a
  network-unreachable host or a USB wedge (`host_recovery.py`
  `UNREACHABLE_REASON_PREFIX`). The reconciler (every `HIL_AVAIL_RECONCILE_S`,
  default 30s) re-probes with backoff **up to `max_attempts` (3)**.
- **permanent** — never re-probed; a human statement ("not wired to bench").
- **The trap: exhausted retries freeze the flag.** After 3 failed probes the
  device is *never probed again* — `reason` text like "back ~150s" keeps
  rendering forever. Flags observed frozen for **17 days** (2026-06-15 →
  2026-07-02) while the hardware was healthy. If `/v1/targets` disagrees with
  reality, suspect the flag, not the bench.

### Un-freezing

Until the retry/rectify endpoint exists, reset the budget and let the
reconciler prove the device (it only heals what actually probes healthy):

```sql
-- on the controller host, against the live DB (HIL_DB_PATH):
UPDATE devices SET retry_attempts = 0, retry_after = NULL
WHERE status != 'available' AND unavailable_kind = 'temporary';
```

Then watch `/v1/targets`. By default (`HIL_AVAIL_ACTIVE_PROBE` unset/true)
a device that is already enumerated heals at once without any power switched;
absent devices get serialized active probes that power-cycle each channel
(~30–60s per device), so a full bench takes minutes, not one tick. With
`HIL_AVAIL_ACTIVE_PROBE=false` (opt-out) the probe is **passive**: it never
switches solenoids or bridge ports, so an idle-off on-demand DUT stays flagged
with reason `... (passive probe; power not switched ...)` until a job or you
power it.

### What the presence probe needs (or it can never pass)

The probe SSHes the host and checks the device's node: `serial_port` first,
falling back to `hub_port_path`. Two failure modes that look like dead
hardware but are data problems:

1. **`serial_port` NULL, only a busid** (`1-1.1.3`): the probe does
   `test -e 1-1.1.3` — never true. Fix: set `serial_port` to the real by-path
   node, pattern `/dev/serial/by-path/platform-<usbctrl>.usb-usb-0:<port>:1.0`
   (busid `1-1.1.3` → port `1.1.3`). Confirm by powering the channel and
   listing `/dev/serial/by-path/` on the host.
2. **SBC DUTs** have no USB node at all — the probe returns false forever.
   Restore them directly (`status='available'`, clear the unavailable columns)
   once you've confirmed host SSH works.

### When the reconciler switches power (and when it won't)

With `HIL_AVAIL_ACTIVE_PROBE` unset/true:

1. **Presence first.** The probe checks passively before any power action. A
   device that is already there (you powered it by hand, a job left it on) is
   **never switched**: it heals with reason `present before power probe`
   (controller log + `availability.healed` audit-log row). Present but dmesg
   shows USB errors for that busid / hub port → unhealthy, still no power
   switched. tty node missing but `/sys/bus/usb/devices/<hub_port_path>`
   there (bootloader, crashed firmware, no CDC) → unhealthy, **not switched**.
   A pre-check that fails (SSH error/timeout, bridge error) is not "absent":
   nothing is switched and the reason starts `presence pre-check failed`.
2. **Absent → active probe.** `solenoid_channel` devices: power on → await
   enumeration ≤25s → dmesg clean → power **off** again. `power_control:
   bridge-port` devices: switched on and back to their observed prior port
   state (a port already on is only observed; a port whose state can't be read
   is never switched).
3. **Restore rule.** Only an observed state is restored. A solenoid channel is
   switched only when neither the tty node nor the USB device
   (`hub_port_path`) is enumerated, i.e. the board was off, dead or unplugged;
   it goes back off afterwards (on-demand power; jobs power their own
   channel). Without a `hub_port_path` a powered board with no tty can't be
   told from an off one, so give every solenoid device one.
4. **Shared solenoid channel → never switched.** If two or more device records
   share a host + `solenoid_channel`, the probe only checks passively and logs
   a warning (reason `... shared with <ids>; power not switched ...`). It can
   only see device records: a channel that feeds unrecorded boards (rpi-hil003
   ch0 feeds a whole hub, with no device record on ch0) is never switched
   because no device claims it. If you give one of those boards the channel,
   record the others on it too.
5. **Overrides**, for a presence check that can lie (a hub that enumerates
   while the DUT behind it is dead): `HIL_AVAIL_FORCE_POWER_PROBE=true` (all
   devices) or `force_power_probe: true` on one device (topology YAML or
   `PATCH /v1/devices/{id}`; save it with `POST /v1/topology/save`) skips the
   presence-first check and always power-probes. A shared channel is only
   switched with the separate per-device `allow_shared_channel_probe: true`.

With `HIL_AVAIL_ACTIVE_PROBE=false` everything is checked passively (no power
switched, overrides included). Channel-less MCUs are expected to be
always-powered.

## Power, BOOTSEL, and hands-on channel control

Each bench host has MCP23017-driven solenoid banks (16 ch, A/B). Controls,
most- to least-preferred:

- **Web UI** usb-ip page: per-host On / Off / Cycle per channel.
- `scripts/solenoid_hub_cli.py` — same from a shell.
- On the host itself: `~/turn_on.sh <ch>` / `~/turn_off.sh <ch>` (these are
  what jobs and probes call).

RP2040/Pico boards add `bootsel_channel` (+ `bootsel_inverted` when the
mechanical rig presses BOOTSEL on relay-OFF): flashing them is BOOTSEL-held
power sequencing, not an esptool bootloader touch. Native-USB-JTAG ESP32-S3
boards holding a latched I2C mux need `power_cycle` with
`reset_via: "esptool"` — a soft reset that keeps the solenoid mapped (see
hil-i2c-strands).

### Solenoid button model: short = ON, long = OFF

A bank-A solenoid presses a hub port's soft power button. A **short** press
turns the port ON, and pressing it when the port is already on changes
nothing. A **long** press turns it OFF. So:

- **ON** = one short press (0.2 s).
- **OFF** = first make the state known, then press once, long:
  1. 2 short ON presses, ~3 s apart.
  2. Wait 3 s or more.
  3. ONE isolated long press, held 3.0 s by default.

  `turn_off.sh` and the controller (`SolenoidHubAdapter.port_off`, and so
  every job, probe, web button and learn-usb) do exactly this. Every press is
  a CLI `port_on <ch> --on-duration <s>`. The CLI's own `port_off` always sends
  a short press 0.5 s before the hold, so it is no longer used for bank A.
  Bank B (BOOTSEL) keeps its old `port_off` release.
- **Per-host timings.** Set them in the topology host entry:
  `solenoid_timing: {off_hold_s: 3.0, normalise_presses: 2, normalise_gap_s:
  3.0, pre_off_wait_s: 3.0, on_press_s: 0.2}`. Any subset works; the rest keep
  the defaults. `GET /v1/hosts/{id}` shows them. The controller passes them to
  `turn_off.sh` as `HIL_SOLENOID_*` env vars plus the hold as `$2`. The
  host's `off_hold_s` is a **floor**: a stage's `off_s` / `recover_off_s` may
  lengthen the hold for one job but a shorter value is raised to the host's
  (logged); unset, every path (recovery cycles included) uses the host's
  value. A 3.0 s hold is unmeasured on rpi-hil003, so keep it until a press is
  seen to drop a port. Bank-B (BOOTSEL) presses keep the CLI default pulse
  whatever `on_press_s` says.
- **All OFF (web button) is the only bulk OFF**, and manual: it sends ONE long
  press per bank-A channel, no normalising ON (that would power every idle-off
  port up at once), skips hub feeds and channels whose device is on a protected
  USB path, and reports each channel verified / not verified / no device.
  Nothing automatic calls it (learn-usb switches only its own channel). There
  is no `~/all_off.sh` any more: it could not see the hub feeds, and
  `setup-hil-host.sh` removes an old copy.
- By hand: `~/turn_off.sh <ch> [hold] [post_off_wait]`. On a deployed
  `turn_off.sh` older than this sequence, the second argument is still the
  hold, but the script sends short-then-long.

### Power-off must drop the DUT (`power_control_ineffective`)

An OFF only counts if the device leaves the bus **and stays gone**: absent on
consecutive polls spanning `absent_confirm_s` (4 s), starting within
`disappear_timeout_s` (10 s), and still absent right before the ON. One
absent poll is not enough: a native-USB board drops off for 1-3 s on every
watchdog reset, and a boot-looping one every few seconds; either would turn a
dead switch into a "verified" OFF. Presence is sampled after the normalising
ON presses (so a port that was off is verified too, and a board mid-reset is
still seen). Limitation: a board whose own reset keeps it off the bus longer
than `absent_confirm_s` looks like a working OFF; raise `absent_confirm_s` for
it. Every power-off-then-on path checks the DUT's node (bridge: busid):

- `power_cycle`, recovery inside `enter_bootloader` and `flash`, SAM tier-2,
  `enter_bootsel` and the native-USB BOOT strap (BOOTSEL is still released),
  and the bridge and `um-hub` paths. A Smart USB Hub's read-back proves VBUS
  switched off, but a board powered from elsewhere still stays up.
- The teardown OFF and learn-usb.
- The reconciler probe and the post-reboot sequential bring-up.
- The web Off and Cycle buttons, and `POST /v1/devices/{id}/power` (MCP
  `device_power`).

If the device was enumerated before the OFF and did not stay gone:

- The port is pressed back to ON, the known state (two short presses). If
  that restore fails too, the error says so (`power restore to ON FAILED`)
  and still names the ineffective OFF.
- Stages fail with `power-off had no effect on <device> (<backend>
  <channel/port>): device still enumerated ...`
  (`PowerControlIneffectiveError`). That is an **infra error**: never a
  verdict, never a host wedge, never a reboot.
- A Smart USB Hub port whose read-back proved VBUS off reports
  `um-hub port reported off but <device> still enumerated: back-powered or
  wrong port mapping` (`power_backfeed_suspected`, also infra).
- Job teardown emits a `power_control_ineffective` job event and flags the
  device `temporary` unavailable (reason `power_control_ineffective: ...`,
  rechecked by the reconciler after 15 min). A presence check that fails
  before the OFF only means "not verified": no warning, no re-power.
- The probe and bring-up log the same message and report it; a probe still
  answers "present".
- learn-usb fails. The web buttons show "OFF had no effect".

A device with `require_power_drop: false` (topology / `PATCH
/v1/devices/{id}`) only gets the miss logged, on every path (manual, API, MCP,
stages, teardown, probe, bring-up); a stage's `require_power_drop` overrides
the device. Use it for a board known to keep power from somewhere else (a
barrel jack, VIN, a back-powering shield, a separate always-on log UART). If every channel on a host shows this, suspect the solenoid driver
itself: its supply, its wiring, or plunger alignment (rpi-hil003, 2026-12).

### Smart USB Hub ports (`power_control: um-hub`)

rpi-hil003's DUTs at `1-1.1.1.2`..`.7` sit behind an Unexpected Maker Smart
USB Hub (`http://192.168.1.108`, fw 2.3.0). `uhubctl` does **not** cut their
power (the hub reports ganged power; it only detaches logically): the hub's
HTTP API does, per port, with read-back. API port `n` = USB port - 1.

- **Never** touch `1-1.1.1.1` (n=0): it is the hub's own ESP32-S3. esptool,
  serial open, reset or uhubctl on it reboots the hub controller and drops
  all six DUT ports. The controller refuses it in every path.
- Read first: `GET /v1/devices/{id}/power` (port state, mA, `power_mode`) or
  `GET /v1/hosts/rpi-hil003/power-hubs` (all six ports). A port that is `on`
  with ~0 mA and `occupied: false` has nothing plugged in.
- Switch one port: `POST /v1/devices/{id}/power {"action": "on"|"off"|"cycle"}`
  (MCP `device_power`, or the device's buttons in the web UI). Audited.
- Never bulk-OFF; never change the hub's `power_mode` or other settings from
  scripts (an operator decision; the ports are set to `boot`, all on at hub
  start-up).
- Devices: `power_control: um-hub` + `power_hub: {url, port}` (PATCH or the
  device form). Jobs leave an on port on; the presence probe restores a port
  it switched on back to off.

## Board rescue (probe → BOOTSEL → reflash)

When a DUT itself is the problem (dead firmware, bricked app, unknown state),
drive the **rescue stages** through a normal firmware-bench job instead of
ad-hoc SSH: set `params.bare: true` (no protoMQ) and `window_minutes: 0`, or
use the web page `/ui/rescue/{device}`. Work **non-destructively first**:

1. **Probe** — `serial_probe` (preset `RESCUE_PROBE_STAGES`: start_serial_log +
   pokes enter/ctrl-C/enter). The verdict classifies the console:
   `circuitpython_repl` / `micropython_repl` → the board is alive, fix the code,
   don't reflash; `circuitpython_safe_mode` → read the safe-mode reason in the
   `serial-probe.log` asset; `boot_banner_detected` → boot-looping, go to step 2;
   `silent` → USB/port/power problem first (triage order below), then step 2.
2. **Bootloader entry** — still non-destructive:
   - RP2040/RP2350: `picotool_rescue action: info` (its BOOTSEL fallback holds
     the press solenoid + power-cycles when nothing answers), or `enter_bootsel`
     directly. Needs `devices.bootsel_channel` (+ `bootsel_inverted` where the
     rig presses on relay-OFF).
   - ESP32 family: `esptool_rescue action: chip_id` — enters the ROM download
     loader via the full 1200-touch → USB-JTAG reset → hub power-cycle ladder
     and reads identity without touching flash.
   - SAM/SAMD boards: `bossac_rescue action: info` — 1200-touch into SAM-BA
     (`bootloader_entry: auto`) and read the device identity without touching
     flash.
3. **Reflash / erase** — only once identity reads back: `picotool_rescue
   action: load` (or `erase`), `esptool_rescue action: erase_flash` /
   `write` @ `address` (then a `power_cycle` to boot it), or `bossac_rescue action: write` (combined
   erase+write+verify at the SAM app offset; the bootloader survives). Erase and write are
   destructive; a rescue job failing at step 1–2 is an **infra signal**, not a
   reason to erase.

**picotool must be installed on every bench host that owns RP2040/RP2350 DUTs**
(>= 2.0 for `erase`). Full stage opts: `docs/api.md` "Board rescue"; design +
phase-2 (UART rescue of dead-USB ESP32s via a cross-wired CircuitPython helper
running adafruit_miniesptool): `docs/notes/board-rescue.md`.

### Bridge-hosted DUTs: rescue through the bridge

For a DUT on an esp-usbip-bridge (its `hub_host_id` is a bridge host) the
bridge itself can interrogate, reset, console-peek and flash it: the
**Through the bridge** panel on `/ui/rescue/{device}`, Route **through the
DUT's bridge** on `/ui/tools`, or a bare job with `bridge_rescue` stages
(`docs/api.md` "On-bridge rescue"). Rules:

- **Gate on capabilities, not firmware.** Check
  `GET /v1/bridges/{host}/capabilities`: the action needs its feature
  `usable` (`console`, `reset` + the mode in `reset.modes`, `flash_esp`,
  `flash_picoboot`, `flash_samba`, `flash_uf2`, `device_info`). A bridge with
  `pre_1_0: true` gets none of it even if you know its firmware has the
  endpoints — use the USB/IP path (`esptool_rescue` etc.) there.
- **USB/IP and on-bridge rescue exclude each other.** The bridge answers 409
  while a client has the device imported (or a capture/job holds it): stop the
  job/lease holding the attach, then retry. A `bridge_rescue`-only job never
  attaches.
- **Never changes port power.** Resets are the bridge's DTR/RTS / USB-JTAG /
  1200-baud / PICOBOOT sequences. A DUT on a root port (`hub: null`, e.g. the
  S31 on usbip-s31-d19bee `1-1`) has no switchable power at all; don't add a
  `power_control` for it.
- **The bridge HTTP server is single-threaded**: a console peek blocks its API
  (not USB/IP) for up to 12 s. Don't poll other bridge endpoints in parallel.
- **Capabilities fetch failed?** The host/USB-IP pages show a *stale* badge
  with the error and keep the last good document; the host is not disabled.
  Check reachability (`GET http://<bridge>/api/info`) before blaming the DUT.

## Host-level failures

- **unreachable** (`No route to host`, SSH drop mid-stage): the host's devices
  get flagged temporary; hosts usually self-recover (Pi reboot ≈3–5 min for a
  dwc_otg wedge). `HIL_AUTO_HOST_REBOOT` (default false) gates automatic
  reboots; when it's off, recovery is: fix/reboot the host, then un-freeze
  flags as above.
- **USB wedge vs one lost DUT.** A DUT that never comes back after full
  recovery is only called a host wedge (`HostUsbWedgedError` → host
  `reboot_required`) with **host-level evidence**: host-controller errors in
  dmesg (dwc2 / dwc_otg / xhci: `HC died`, `Timed out waiting for FSM`,
  `ChHltd ... error`), the DUT's parent hub missing from
  `/sys/bus/usb/devices`, or an always-on peer (a device with no on-demand
  channel of its own) missing **together with its own parent hub**. A peer
  that is gone while its parent hub is still enumerated is that hub's ports
  switched off (rpi-hil003: the Maker smart hub's controller reset and booted
  with its six DUT ports off, hub 1-1.1.1 still on the bus). A Pi reboot does
  not bring those back, so it is reported as "downstream hub ports off", never
  as a wedge; a peer whose parent hub is unknown never counts either.
  Per-device lines (`error -71`, `unable to enumerate`) do not count: a blank
  board produces those by itself. Without evidence the job fails with
  `DutLostError`: only that device is flagged unavailable (`DUT lost from USB
  ...`), the host is NOT flagged, and no auto-reboot follows. The reason names
  what the job last did to the board ("right after this job's erase"). The
  classic case is a native-USB ESP32-S2 erased by the job: with no app its ROM
  does not enumerate until BOOT (GPIO0) is held during RESET, so it needs
  manual BOOT+RESET.
- **Hub-feed channels.** A solenoid channel can feed a whole downstream hub
  (rpi-hil003 ch0 powers the Maker smart hub at 1-1.1.1). List it on the host:
  `hub_feed_channels: [0]` in the topology (round-trips through seed / export /
  `POST /v1/topology/save`; shown on `GET /v1/hosts/{id}`). The guard is in
  `SolenoidHubAdapter` itself: `port_off`, `power_cycle`, `samd51_uf2` and
  `bootsel_entry` on a feed raise `HubFeedChannelError`, and `all_off` presses
  OFF only on the other bank-A channels. So the web "all off" button, the
  per-channel and per-device off/cycle buttons, BOOTSEL, stages and recovery
  can never cut it (an ON pulse is allowed: it does not toggle the latch). The
  controller also never switches it before a reboot, in the bring-up, in the
  presence probe (even with `force_power_probe`), or as job power; a stage's
  power-cycle recovery uses an `esptool` reset instead. Devices behind it
  count as always-on peers for wedge evidence.
- **Protected USB paths.** `protected_usb_paths: ["1-1.1.1.1"]` on a host (in
  topology; round-trips like `hub_feed_channels`) lists USB devices that are
  infrastructure, never DUTs: rpi-hil003's `1-1.1.1.1` is the Maker hub's own
  ESP32-S3 controller, and an esptool reset on it drops every Maker DUT port.
  Matching is exact on the port chain (`1-1.1.1.1` never matches
  `1-1.1.1.10`; a by-path node matches on its `usb-0:<chain>:` segment). The
  seeder skips (and logs) a device record at such a path; `PATCH
  /v1/devices/{id}` and the web device form refuse one (422 / form error); the
  job gate refuses a job whose device addresses one; `run_stages` refuses any
  stage whose `port` (or similar) points at one; the power-up never uhubctls
  one; and it is never a wedge-evidence peer. Never esptool, open, reset or
  uhubctl it by hand either.
- **Host power-up** (`host_recovery.power_up_host`): the post-reboot routine,
  also run on demand with `POST /v1/hosts/{id}/power-up` (MCP tool
  `power_up_host`). **After a manual reboot of a bench host, call it**: it
  powers USB up per the host's `power_up`, verifies the tree, and, if the host
  was `reboot_required`, clears the wedge flag when the tree is whole. It is
  refused (409) while jobs run on the host. Modes:
  - `sequential` (default): one device channel at a time, on → wait for its
    node → dmesg check → off again (on-demand idle state; avoids re-wedging
    dwc_otg).
  - `cascade`: for cascaded hubs whose downstream section only enumerates once
    every upstream port is on (rpi-hil003: two Genesys hubs 1-1 + 1-1.1, then
    the Maker hub behind 1-1.1.1). Every port in `order` is turned on, in
    order, then each `after_channels` step runs, then again: at least
    `min_passes` (2) full passes, repeating until `ls /sys/bus/usb/devices`
    stops changing (cap `max_passes`, 4), then each device node is checked
    passively. Only ON actions; ports are **left on**. Optional `uhubctl:
    [{hub: 1-1.1, ports: [1, 2, 3, 4]}]` adds hub port power once that hub has
    enumerated (`sudo -n uhubctl`; uhubctl only detaches logically on the
    Maker hub, so do not list 1-1.1.1 there).
  - Hub-feed channels are never pressed: they are **verified** ON by their hub
    enumerating. `expect_hubs` (plus the parent hubs of always-powered devices)
    must all be in sysfs afterwards, or the result is `ok: false` with
    `missing_hubs`.
  - `after_channels: [{type: <name>, ...}]` runs registered handlers
    (`host_recovery.register_power_up_hook`) after the channel presses of every
    pass. The Smart USB Hub step is built in: `{type: um-hub, url:
    http://<hub>, usb_path: <the hub's USB path>}` switches ON (only) every
    `um-hub` DUT port of that hub that reads off, and declares the hub so
    each such device must sit at `<usb_path>.<port + 1>`. A step that fails
    (or has no registered handler) on the last pass fails the power-up
    (`ok: false`, "after_channels step(s) FAILED").
  Example: `power_up: {mode: cascade, order: [4, 5, 6, 1, 2, 3], expect_hubs:
  ["1-1", "1-1.1", "1-1.1.1"]}`.
- **Host reboot sequence** (`host_recovery.reboot_host`; automatic only with
  `HIL_AUTO_HOST_REBOOT=true`): `sudo reboot` → wait → host power-up (above).
  Nothing is switched off before the reboot (the reboot re-enumerates USB
  anyway); `power_up: {pre_off: true}` opts in to pressing OFF on each
  device-record channel first (never a hub feed). If the host comes back but
  an expected hub stays dark, the host is set `available` again (a second
  reboot cannot light that hub, so it is not retried in a loop) and its
  wedge-flagged devices stay unavailable with a reason naming the hub (`host
  up, hub not enumerated: ...`).
- **Permanent flags survive a wedge.** Flagging a host's devices for a wedge or
  an unreachable host skips rows already `unavailable_kind: permanent`, so the
  post-reboot "clear wedge-flagged devices" never turns a human's flag back to
  `available`.
- The controller's SSH uses per-host keys from the topology's `ssh_key_path`
  (e.g. `/etc/hil/keys/rpi-hil-fleet`) with known_hosts **disabled** — "I can
  ssh from my shell" and "the service can" are independent facts; test with
  the service's exact key, and vice versa a CLI known-hosts prompt failure
  does NOT mean the service is blocked.

## Infra error ≠ test verdict

The one discipline that keeps bisects and CI gates honest: a failure caused by
the bench is a **retry**, never a pass/fail data point.

- Infra: can't flash, host unreachable mid-job, USB never re-enumerated,
  broker didn't start, a power-off had no effect
  (`power_control_ineffective`). → recover (above), re-run the same ref/build.
  A power-cycle that never dropped the DUT proves nothing, so a run that
  carried on past one could not be trusted. The stage now fails instead.
- Verdict: flashed fine but the app misbehaves (no check-in, crash, wrong
  output). A build that flashes but never connects IS a valid "broken".
- `examples/wippersnapper-arduino/hil-lib.sh` implements the CI side:
  `wait_for_target_available` (bounded wait riding through a host reboot,
  default 360s) and `is_infra_error` (classify before you count). Copy it.

## Quick triage order

1. `GET /v1/targets` — read `kind` + `reason`, note *how old* the story sounds.
2. Host reachable? (`ssh pi@<host>` with the fleet key.) If yes and flags say
   otherwise → frozen flags: reset the retry budget.
3. Device really absent? Power its channel by hand, watch
   `/dev/serial/by-path/` and `dmesg` on the host.
4. Node mismatch? Compare what enumerated against the DB's `serial_port`.
5. Only then suspect the DUT hardware itself.
