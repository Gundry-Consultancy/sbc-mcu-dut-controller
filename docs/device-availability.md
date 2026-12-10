# Device availability & self-rectification

How the controller decides whether a requested target (board model / device) can
run *right now*, how it reports that to callers (CI matrices), and how it heals
transient failures on its own.

This exists because a HIL bench is not a static cloud fleet: a DUT's USB link
wedges, a hub browns out, a board is physically unplugged for a week, or a whole
class of boards simply isn't wired up yet. Callers (e.g. the
`hil-test-suite.yml` matrix on a firmware PR) want to *request a full target
matrix* and have the controller answer truthfully — "ran these, skipped those,
here's why" — instead of hanging on a port that will never enumerate.

## Model

Availability is **DB-backed** (authoritative in `devices`), so it survives
restarts, is queryable, and can be updated at runtime (by an operator, by a
job's outcome, or by the reconciler) without editing files. `run/topology.yaml`
remains the *seed* — it can set an initial `offline`/`reason`, but the live DB
wins (same precedence as the other runtime device fields).

Each device carries an availability triple (columns on `devices`):

| column | meaning |
|---|---|
| `status` | `available` \| `unavailable` (existing column, reused) |
| `unavailable_kind` | `temporary` \| `permanent` (NULL when available) |
| `unavailable_reason` | human string, e.g. `"USB enumeration wedged (error -110)"`, `"board not yet wired"` |
| `unavailable_since` | ISO8601 when it went unavailable |
| `retry_attempts` | self-rectify attempts spent on the current temporary outage |
| `retry_after` | ISO8601 earliest time to attempt rectification again (NULL = now) |
| `last_checked_at` | ISO8601 of the last presence/recovery probe |

`temporary` vs `permanent` is the key distinction:

- **temporary** — a transient fault the controller should *try to heal*: a
  wedged endpoint, a failed enumeration, a hub glitch. Eligible for
  self-rectification (below). Reported to callers as "skipped (temporary:
  &lt;reason&gt;), will retry".
- **permanent** — a standing fact no retry can fix: the board class isn't wired
  to the bench, the device was decommissioned, a known-dead port. Set
  deliberately (operator / topology). **Never retried.** Reported as "skipped
  (permanent: &lt;reason&gt;)".

## Self-rectification (temporary only)

A background reconciler periodically attempts to heal `temporary` outages:

- **Budget:** up to `AVAIL_RETRY_ATTEMPTS` (default **3**) attempts within
  `AVAIL_RETRY_WINDOW_S` (default **180 s**, i.e. "~3 minutes, 3 tries").
- **Cadence:** an attempt runs no sooner than `retry_after`; on each attempt the
  reconciler runs the device's **presence/recovery probe** (see below). On
  success → `status='available'`, clear the availability columns. On failure →
  `retry_attempts += 1`, set `retry_after = now + backoff`.
- **Steady cadence after the burst:** once `retry_attempts >=
  AVAIL_RETRY_ATTEMPTS` the device stays `unavailable/temporary` (it is *not*
  auto-promoted to `permanent` — permanence is a human/config decision) but it
  **keeps being re-probed on a slow schedule**: every
  `HIL_AVAIL_STEADY_RETRY_S` (default **900 s**). Spending the budget means
  *slower*, never *frozen* — a host that comes back an hour later heals without
  operator action. Set `HIL_AVAIL_STEADY_RETRY_S=0` to restore the old
  give-up-after-burst behaviour.
- **Operator retry-now:** `POST /v1/devices/{id}/availability/retry` (or the
  bulk `POST /v1/devices/availability/retry`, or the **Retry** button on the
  web UI devices page) zeroes the budget so the reconciler re-probes on its
  next tick. `permanent` devices are skipped/409 — edit the device instead.

The policy is a pure function (`availability.next_retry(...)` → `attempt now? /
wait until / give up`) so it is unit-tested without a bench; the reconciler is
the thin async wrapper that calls it on a timer.

### Presence probe

"Is this device actually here?" Cheapest first, escalating only as needed:

1. **Enumeration check** — does the device's `serial_port` / `hub_port_path`
   resolve on its host (the `/dev/serial/by-path` node exists)? This is the
   default `temporary→available` healer and matches how the bench already
   reasons about presence.
   **By default the probe may switch power** (`HIL_AVAIL_ACTIVE_PROBE`,
   default `true`), because a device on on-demand power (a `solenoid_channel`,
   or `power_control: bridge-port`) is idle-off and could otherwise never pass.
   Power is switched under these rules, in order:

   - **Presence first.** Before any power action the probe checks passively
     (the by-path / sysfs node on an SSH host, `GET /api/usb/devices/{busid}`
     on a bridge). If the device is already there, power is **not touched**:
     a board someone powered by hand, or a job left on, stays on. The device
     heals, and the reconciler logs and writes an `availability.healed`
     audit-log row with reason `present before power probe`. On an SSH host a
     present node with USB errors in dmesg is reported unhealthy, still
     without switching power. The dmesg check counts only lines for the
     device's own busid (`usb <hub_port_path>:`) or its hub port
     (`usb 1-1-port2:`) when the device has a `hub_port_path`, else the whole
     host's tail.
   - **Enumerated without a tty → not switched.** If a solenoid device has a
     `serial_port` and a `hub_port_path`, and the tty node is missing but
     `/sys/bus/usb/devices/<hub_port_path>` exists, the board is powered and
     enumerated without a serial port (UF2/BOOTSEL bootloader, crashed
     firmware, CDC not up). It is reported unhealthy
     (`USB device <busid> enumerated on <host> but <node> missing ...`) and
     its channel is not switched.
   - **A failed pre-check is not "absent".** If the pre-check itself fails
     (SSH error or timeout, an unexpected `test -e` exit status, a bridge that
     answers with an error), nothing is switched; the device is recorded
     unavailable with `presence pre-check failed on <host> (<error>) ...` and
     the reconciler tries again on its next pass.
   - **Absent → active probe.** Solenoid channel: on → await enumeration
     (≤25 s) → dmesg clean → off (verified: see "Power-off verification"
     below). Bridge port: the probe reads the port's
     power first. Already on → observe only and leave it on. Off → on → await
     the busid → off. **Unknown** (the bridge's hub listing failed or does not
     show the port) → passive check only, no power calls.
   - **Restore rule.** The probe only puts back the power state it observed.
     A present device was not switched, so there is nothing to restore. A
     solenoid channel has no state readback, so the probe infers it: it only
     switches a channel when neither the tty node nor, if `hub_port_path` is
     set, the USB device under `/sys/bus/usb/devices/` is there. Such a board
     is not enumerated at all: it was off, or it is dead or unplugged. The
     channel then goes back off after the probe (on-demand power: the idle
     state is off, and a job powers its own channel). The inference is weaker
     for a device with no `hub_port_path`: a powered board in a bootloader
     with no tty looks the same as an unpowered one, so give every solenoid
     device a `hub_port_path`. A bridge port is restored to its observed state.
   - **Shared solenoid channels are never switched.** If more than one device
     record has the same solenoid channel on the same host (key:
     `hub_host_id` or `host_id`, plus `solenoid_channel`; every status counts),
     switching it would power-cycle the other boards too. The probe then checks
     passively only, logs a warning and records
     `... solenoid channel N is shared with <ids>; power not switched ...`.
     Only the per-device `allow_shared_channel_probe: true` lifts this guard;
     `force_power_probe` (device or global) does not. The guard can only see device records. The probe only
     ever switches a device's own `solenoid_channel`, so a channel no device
     record carries (today: rpi-hil003 ch0, which feeds a whole hub) is never
     switched. If one board on such a channel is given `solenoid_channel`,
     record the other boards on it with the same channel too, or the guard
     cannot tell that the channel is shared.
   - **Hub-feed channels are never switched, by anything.** List a channel that
     feeds a whole hub on its host (`hub_feed_channels: [0]` in the topology;
     rpi-hil003 ch0 is set). The probe then checks a device on it passively
     only, whatever the overrides (per-device `force_power_probe` included);
     reboots, bring-ups, job power and stage recovery skip it too.
   - **Overrides** for a device whose presence check can lie (a hub that
     enumerates while the DUT behind it is dead): `HIL_AVAIL_FORCE_POWER_PROBE=true`
     (every device) or `force_power_probe: true` on the device (topology YAML,
     `PATCH /v1/devices/{id}`, round-trips through `POST /v1/topology/save`)
     skips the presence-first check and always runs the active probe. It does
     not lift the shared-channel guard: that is the separate per-device
     `allow_shared_channel_probe: true` (set both for a device that must always
     be power-probed on a shared channel). No override switches anything when
     `HIL_AVAIL_ACTIVE_PROBE=false`. Not to be
     confused with `power_control: bridge-port:force`, which only makes the
     bridge accept a port POST on a hub that doesn't report per-port switching.

   **Opt out** with `HIL_AVAIL_ACTIVE_PROBE=false`: the probe is then passive,
   never switches a solenoid or bridge port, reads an idle-off device as
   absent and records `... (passive probe; power not switched ...)` as the
   reason; the device stays flagged until a job or an operator powers it.
   Wedged-host recovery (`HIL_AUTO_HOST_REBOOT`, default off) is separate: it
   reboots the whole host and brings each channel up in turn afterwards, and
   the presence-first rule does not apply to it.
2. **Recovery action (optional, opt-in per device)** — for a known-wedgeable
   native-USB DUT, a bounded recovery (solenoid power-cycle → re-probe) may be
   attempted on the *last* retry before giving up. Off by default; gated so the
   reconciler never thrashes hardware.

Live presence can also be updated *opportunistically*: any job that flashes /
serial-captures a device reports success/failure back, nudging availability
without waiting for the reconciler tick.

### Power-off verification (`power_control_ineffective`)

A power switch can accept an OFF and do nothing. A solenoid that no longer
actuates, a port that ignores the request, or a board powered from elsewhere
all look like success to the caller. On rpi-hil003 (2026-12-09) no solenoid
OFF dropped any port. `power_cycle` only warned "device still enumerated" and
carried on, so a smoke run made two no-op power cycles and then reported a
false pass. Now every power-off-then-on path checks that the device left the
bus.

**The rule.** If the DUT was enumerated before the OFF (its by-path node, or
its busid on a bridge) it must then be **continuously gone**: absent on
consecutive polls spanning `absent_confirm_s` (4 s), starting within
`disappear_timeout_s` (10 s). Paths that switch power back ON also check it
once more right before the ON. Otherwise the OFF had no effect. Then:

1. Power goes back to the known-ON state (two short ON presses, or the port on).
2. The path reports `power-off had no effect on <device> (<backend>
   <channel/port>): device still enumerated ...`, which is
   `power_control_ineffective`.

Why sustained: a native-USB board (ESP32-S2/S3 CDC, RP2040, SAMD) drops off
the bus for 1-3 s on every watchdog reset (WipperSnapper without a broker
resets every 30-110 s), and a boot-looping board re-enumerates every few
seconds. With a single absent poll, such a board would turn a dead switch into
a "verified" OFF. A blip that comes back, or a boot loop, now fails.

**Limitation.** Presence alone cannot tell a working OFF from a board whose
own reset keeps it off the bus for longer than `absent_confirm_s`. Raise
`absent_confirm_s` on the stage for such a board.

**When the pre-OFF presence is sampled.** For a solenoid, after the
normalising ON presses, during the pre-OFF wait (polled for 3 s, so a board
that is mid-reset at the first look still counts). A port that was off is
then on, so its OFF is verified too. A DUT that is still absent then, or a
check that fails (SSH error), cannot prove anything: the job log says "the OFF
cannot be verified" and nothing fails. After the OFF a failed check counts as
"still present", never as proof that the power dropped.

**What each path does with it:**

| Path | Result |
|---|---|
| `power_cycle` stage (solenoid, bridge, `um-hub`), recovery power-cycles inside `enter_bootloader` / `flash`, SAM tier 2, `enter_bootsel` and the native-USB BOOT strap | Fail with `PowerControlIneffectiveError`, an infra `StageError`. It is raised before any host-wedge classification, so a host is never flagged or rebooted for it. |
| Smart USB Hub (`um-hub`) | The hub's read-back already proved VBUS off, so a DUT that stays is back-powered or mapped to the wrong port: `um-hub port reported off but <device> still enumerated: back-powered or wrong port mapping` (code `power_backfeed_suspected`; still infra, same handling). |
| Job teardown (on-demand OFF) | A `power_control_ineffective` job event, an `INFRA WARNING at teardown: ...` job-log line, and the device is flagged `temporary` unavailable with `unavailable_reason` starting `power_control_ineffective` (`retry_after` 15 min; the reconciler's presence probe then clears it, as the board itself is fine). Never says "de-energised". The verdict already stands. A failed presence check before the OFF only means "not verified": no warning, no re-power. |
| Reconciler probe (`validate_presence_active`) | The device still counts as present (it is there; its switch is the problem). The message becomes the heal reason. |
| Post-reboot sequential bring-up | Recorded in `PowerUpResult.power_off_ineffective` and in the summary. This is not a failed power-up. |
| learn-usb (`UsbFingerprintAdapter`) | Switches only the device's own channel (never a bulk OFF). Fails with the message. No IDs are recorded from a cycle that never happened. |
| Web Off / Cycle buttons | Show "OFF had no effect". Verified when the device (or the one device on that channel) has a `serial_port`. The host channel buttons refuse a channel whose device is on a protected USB path. |
| `POST /v1/devices/{id}/power` `off`/`cycle` (and MCP `device_power`) | The action fails with the message (any backend). Verified by the device's `serial_port`, or by the busid on a bridge; the response's `verification` says what was checked. |

**Opt out** for a board known to keep power from another source (a barrel
jack, VIN, a back-powering shield or log UART): the device field
`require_power_drop: false` (topology, `PATCH /v1/devices/{id}`) covers every
path above; a stage's `require_power_drop` overrides the device for that
stage. The miss is then only logged and the run continues; teardown does not
flag the device.

**Hold floor.** A stage's `off_s` (and `recover_off_s` in the recovery
cycles) may lengthen the solenoid's long press but never shorten it below the
host's `solenoid_timing.off_hold_s`; a shorter value is raised to it (logged).
Unset, the host's hold is used everywhere, recovery included.

**Bulk OFF (`All OFF` button).** Manual only: nothing automatic calls it
(learn-usb and the reboot paths switch single device channels). It sends ONE
long OFF press per bank-A channel and nothing else: no normalising ON first,
which would power every idle-off port up at once (and, on a host whose OFF
does not work, leave everything ON). It skips hub-feed channels and any
channel whose device is on a protected USB path, and reports each channel:
`verified` (its device left the bus and stayed gone), `not verified` (still
enumerated: the OFF did nothing; the port is left as is), `unverified` (the
device was not enumerated before), `no device`, `skipped` or `failed`. The
title only says "All channels OFF" when every channel was verified. There is
no host-side `all_off.sh` any more: it could not see the hub feeds
(`setup-hil-host.sh` removes an old copy).

**Solenoid OFF sequence.** A short press turns the hub port ON and a long
press turns it OFF, so an OFF is sent as:

1. 2 short ON presses, 3 s apart, to normalise the latch.
2. A wait of 3 s.
3. ONE isolated long press, 3.0 s.

The timings are per host (topology `solenoid_timing`; see the
hil-bench-recovery skill). The old short-long-short-long pattern (CLI
`port_off` called twice) is gone. `turn_off.sh` sends the same sequence.

## API

`GET /v1/targets` → the availability matrix callers consume:

```json
{
  "targets": [
    {"target": "qtpy_esp32s3_n4r2", "device_id": "mcu-qtpy-...", "host_id": "rpi-hil006",
     "available": true, "status": "available", "kind": null, "reason": null,
     "host": {"model": "Raspberry Pi 4 Model B", "cpu_cores": 4, "mem_total_kb": 4194304,
              "load1": 0.3, "speed_score": 8.1}},
    {"target": "feather_esp32s2", "device_id": "mcu-feather-...", "available": false,
     "status": "unavailable", "kind": "temporary",
     "reason": "USB enumeration wedged", "retry_after": "2026-06-14T16:20:00Z"},
    {"target": "metro_esp32s2", "device_id": "mcu-metro-...", "available": false,
     "status": "unavailable", "kind": "permanent", "reason": "not wired to bench"}
  ]
}
```

`target` is the **build-job target name** (the firmware artifact name), derived
from the device `model`, so a CI matrix can map 1:1 between "what the build job
produced" and "what the bench can run". Same Bearer auth as the rest of `/v1`.

Each record also carries its **host's auto-detected hardware** under `host`
(real board model, CPU/RAM/storage, live load, and a work-speed score) — see
`host_hardware.py`. Detection runs over the host transport (so a Pi Zero W no
longer reports the same static `model` as a Pi 5); an operator can pin any field
via the host edit form (`hw_override_json`, which wins on read). `speed_score` is
a work-speed multiplier vs an idle Pi Zero W (=1.0), refreshed only by the manual
"Benchmark speed" button. Host **and** device ids are renameable in the UI — the
rename cascades to every reference (`topology/rename.py`), so a board swap-out
doesn't orphan job history.

## How CI consumes it (the `hil-test-suite.yml` matrix)

1. The caller's build job produces artifacts named per target
   (`qtpy_esp32s3_n4r2`, ...). The HIL job `needs:` it.
2. The HIL job requests its matrix (today a single entry; in future the full set,
   users subsetting) and calls `GET /v1/targets`.
3. For each requested target:
   - **available** → run the A/B firmware comparison.
   - **temporary-unavailable** → the controller self-rectifies (≤3 tries / ~3
     min); if it heals in time, run; else **skip + report** "temporary:
     &lt;reason&gt;".
   - **permanent-unavailable** → **skip + report** "permanent: &lt;reason&gt;",
     no retry.
4. **Overall status passes if the available subset passes.** Skipped targets
   (temp or perm) never turn CI red — they are listed (with reason + kind) in the
   PR comment so the gap is visible without blocking the PR.

Today every DUT except `qtpy_esp32s3_n4r2` is marked unavailable (the rest of the
bench is offline), so the matrix runs only the QT Py and reports the others
skipped.

## Config knobs (env)

| env | default | meaning |
|---|---|---|
| `HIL_AVAIL_RETRY_ATTEMPTS` | `3` | self-rectify tries per temporary outage |
| `HIL_AVAIL_RETRY_WINDOW_S` | `180` | window the tries are spread across |
| `HIL_AVAIL_RECONCILE_S` | `30` | reconciler tick interval |
| `HIL_AVAIL_ACTIVE_PROBE` | `true` | let the presence probe switch solenoid channels / bridge ports (see "Presence probe"); `false` = observe and record only |
| `HIL_AVAIL_FORCE_POWER_PROBE` | `false` | skip the presence-first check on every device and always run the active power probe (shared solenoid channels still need the per-device `allow_shared_channel_probe`) |
| `HIL_SOLENOID_*` (on the bench host, read by `turn_off.sh`) | see `turn_off.sh` | `OFF_HOLD_S` 3.0, `NORMALISE_PRESSES` 2, `NORMALISE_GAP_S` 3.0, `PRE_OFF_WAIT_S` 3.0, `ON_PRESS_S` 0.2; the controller sets them from the host's `solenoid_timing` |
| `HIL_AUTO_HOST_REBOOT` | `false` | let wedged-host recovery reboot the host (reboot → sequential/cascade power-up with hub verification; hub-feed channels never pressed; no pre-reboot OFF unless `power_up.pre_off`) |

## Status / scope

- **Implemented:** the DB columns (+ idempotent migration) and the `build_target`
  tag; the pure `availability` policy module (temp/perm classification + retry
  budget/backoff); `GET /v1/targets`; and the async reconciler
  (`availability_reconciler.py`, started in the app lifespan, guarded so
  headless/tests don't spin it). **Durability:** the topology seeder's device
  upsert (`ON CONFLICT … DO UPDATE`) does not touch `status` / `unavailable_*` /
  `retry_*` / `build_target`, so DB-set availability survives re-seed (verified
  live); `model` / `capabilities` / port fields stay topology-authoritative.
- **Wedged-host auto-recovery (dwc_otg):** when `enter_bootloader` exhausts all
  recovery, the by-path serial node is still absent, *and* the host shows
  host-level evidence (`host_recovery.WedgeEvidence`: host-controller errors in
  dmesg, the DUT's parent hub missing, or an always-on peer missing together
  with its own parent hub), it raises
  `HostUsbWedgedError`; firmware-bench flags the host's devices
  `unavailable/temporary` (rows already `permanent` are left alone) + the host
  `reboot_required` (and the registry refuses new jobs on them). Without that
  evidence it raises `DutLostError` instead and flags only the device (a blank
  native-USB ESP32-S2 erased by the job is the 2026-12-09 example). The
  reconciler then drains in-flight jobs and — gated by `HIL_AUTO_HOST_REBOOT` —
  reboots the host (`sudo reboot` → wait → `power_up_host`: sequential
  on/check/off per device channel, or `cascade`: every port on in order, ≥2
  passes until the USB tree is stable, ports left on; a host
  `hub_feed_channels` entry is never pressed, only verified by its hub
  enumerating) and clears the wedge-flagged devices. Nothing is switched off
  before the reboot unless `power_up.pre_off: true`. A host that comes back
  with an expected hub dark is not rebooted again; its devices stay flagged
  with the hub named. After a **manual** reboot, run `POST
  /v1/hosts/{id}/power-up` (MCP `power_up_host`). See `host_recovery.py` and
  the hil-bench-recovery skill.
- **Next** (see [`HANDOFF.md`](HANDOFF.md) for the full plan):
  1. **Tolerate a host reboot between test runs** — a CI job runs 3 firmware-bench
     jobs in sequence; an auto-reboot mid-job must not hard-fail the rest.
     **Controller half done:** `mark_host_wedged` now sets `retry_after = now +
     HIL_HOST_REBOOT_ETA_S` (default 300 s) on the flagged devices and the reason
     notes "back ~Ns", so `/v1/targets` advertises the expected downtime.
     **CI half done (local commit `c15e345b`, not yet pushed to PR #930):** the
     shared `hil-lib.sh` `wait_for_target_available` (sleep until `retry_after`,
     bounded ~6 min) runs before each test + re-submit once on a host-offline
     error, so the remaining tests ride through the reboot. ⏳ pending live proof.
     (Last A/B run failed `unknown` *only* because the host went offline mid-run.)
  2. **dmesg presence probe** — the reconciler probe is still a stub (`False`);
     wire it to a by-path-node + `dmesg` USB-error-storm check (auto-clear healed
     outages; proactively flag a flaky host).
  3. **Fully-down host** — the SSH `reboot_host` can't recover an L3-unreachable
     host; distinguish "no route" (wait it out, ~3–5 min) from "up but wedged".

## Smart USB Hub ports (`power_control: um-hub`)

DUTs behind an Unexpected Maker Smart USB Hub (rpi-hil003's `1-1.1.1`: an
ESP32-S3-run 7-port hub, fw 2.3.0) are powered per port through the hub's
HTTP API, **with read-back** (`enabled`, `occupied`, `fault`, volts, mA per
port). Device record:

```yaml
- id: mcu-feather-tft-13-240
  host_id: rpi-hil003
  hub_port_path: 1-1.1.1.4          # USB port 4 of the hub
  power_control: um-hub
  power_hub: {url: http://192.168.1.108, port: 3}   # API port = USB port - 1
```

- **Port numbering.** The API numbers the six DUT ports `1..6` = USB ports
  `2..7` (`hub_port_path` ending `.2`..`.7`). USB port 1 (`1-1.1.1.1`, "port
  0") is the hub's own ESP32-S3: it is **refused** everywhere (PATCH, web form,
  seeder, stages, probe, client), as are the hub's built-in `.8` LAN, `.9`
  card reader and `.10` CH347, and any host `protected_usb_paths` entry.
  `hub_port_path`, when set, must end in `.<port+1>`.
- **Presence probe** (`validate_um_hub_presence`): presence first, as for
  every backend. An enumerated DUT is never switched and the hub is not even
  read. An absent DUT gets one read of its port:
  - unreadable hub -> nothing switched (an unknown state cannot be restored);
  - over-current `fault` -> reported, nothing switched;
  - port **on** -> absent with power on: reported with the port's
    occupied/volts/mA, left on;
  - port off and nothing plugged in (`occupied: false`) -> reported, nothing
    switched;
  - port **off**, occupied -> on, poll the node up to 25 s, then **off again**
    (the observed state).
- **Jobs** switch the port on at start only if it reads off, and at teardown
  restore exactly what they found (these DUTs are normally always on: hub
  `power_mode: boot`). `power_cycle` / recovery stages switch off -> on with
  read-back on every switch and detect the DUT leaving and returning.
- **Failures** (HTTP error, timeout, or a read-back that disagrees: the hub
  answers `200` and ignores a switch it does not accept) raise an infra error
  and claim no state change. The port is re-read after a failure and the audit
  records what it really reads (a reply lost over Wi-Fi can follow an applied
  switch); a power-cycle whose OFF failed switches the port back on if it now
  reads off, so a failed cycle never leaves a DUT dark.
- **Configuration** (seed, PATCH, web form): the hub must be declared on the
  DUT's USB host as `power_up.after_channels: [{type: um-hub, url, usb_path}]`,
  `hub_port_path` must be exactly `<usb_path>.<port + 1>`, and no two devices
  may hold the same `{url, port}`. A refused seed leaves the device without
  `power_hub` (its switch refuses to run); PATCH answers `422`.
- **Power, not just `enabled`**: an ON counts only with the hub's `main5v`
  and `upstream5v` present (an enabled port with main 5 V absent is dead,
  LED pink); otherwise it is an infra error.
- **Moving a DUT** (new `hub_port_path` + `power_hub` by PATCH): save the
  topology (`POST /v1/topology/save`). Until then a restart keeps the live
  `power_hub` when the YAML one no longer fits the live `hub_port_path`.
- **Audit**: every switch, from any path, writes `power.um_hub.switch`
  (`{source, device_id, url, n, usb_port, requested, before, after, ok,
  error}`) to `audit_log` and a `WARNING` log line.
- The hub's start-up `power_mode` (`manual` | `boot` | `connect`) is shown
  read-only (`GET /v1/devices/{id}/power`, `GET /v1/hosts/{id}/power-hubs`).
  The controller never writes hub settings, never uses the all-port switch,
  never disconnects or reboots the hub's ESP32-S3.
