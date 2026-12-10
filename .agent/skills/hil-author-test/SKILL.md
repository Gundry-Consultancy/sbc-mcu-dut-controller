---
name: hil-author-test
description: "Author a hardware-in-the-loop (HIL) test script or example against the usbip-hil-controller — flash any firmware on a real bench DUT, drive the running app (power-cycle, secrets, protobuf/I2C injection, strand routing), and assert on captured logs / verdict lines / camera proof. Target-app agnostic; WipperSnapper appears only as a worked example. Use when writing a NEW test/example (a boot/version check, a check-in smoke test, a signal or sensor regression, a custom flash sequence for ESP32/RP2040/SAMD) or a CI step that runs one. Covers the proven stage ORDER per chip family, verdict contract lines, timeouts, and the CI test-array pattern. NOT for: the two-build A/B regression pattern (see hil-firmware-compare); endpoint/auth/job-shape mechanics (see hil-job-api); a single ad-hoc manual flash (submit a firmware-bench job directly)."
---

# hil-author-test

How to write a HIL test against the controller. A test = **flash a firmware on a
real DUT, bring it to a known state, do something, and assert on what the
hardware reported** (serial / broker / esptool logs, optionally a camera crop).
The controller's `firmware-bench` script runs an ordered **stage pipeline**; you
compose stages and assert on machine-greppable verdict lines. Nothing here is
tied to one firmware — any app the bench can flash and observe fits.

Endpoints, auth, the job request shape, and the full stage table live in
**hil-job-api** (and [`docs/api.md`](../../docs/api.md)); this skill is the
*authoring* guide on top of them.

## The shape of every test

1. **Pick a target** — `GET /v1/targets` → run only `available` ones, skip +
   report the rest (temporary → give the controller its ≤3-try/~3-min heal
   budget; permanent → skip now). Never simulate hardware.
2. **Get firmware onto the controller** — `POST /v1/firmware?filename=…` (raw
   body) and use the returned `path`, or set `params.firmware.url` and let the
   controller download it.
3. **Submit a `firmware-bench` job** — `POST /v1/jobs` with a stage pipeline,
   `secrets`, and timeouts (below). Job shape: see hil-job-api.
4. **Wait** — long-poll `GET /v1/jobs/{id}/wait?since=&timeout=`; stop on a
   terminal `state` (`finished|failed|cancelled|error|timeout`). Filter out the
   `serial` log stream so it doesn't drown your poll.
5. **Pull proof** — `GET /v1/jobs/{id}/assets` → download `serial.log` /
   `flash.log` / `protomq.log` (all UTC-ms timestamped) + the `boot_out.txt`
   version. Prefer asserting on the **finished** captured logs over racing the
   live stream — unless the DUT-host itself runs the assertion.

## The proven stage order (don't reinvent it)

### ESP32 combined.bin (esptool)

For classic / UART-bridge ESP32 boards. Native-USB ESP32-S2/S3 boards get their
own default cycle; see the next section.

```
enter_bootloader            # 1200-touch → USB-JTAG reset → hub recovery
erase                       # before/after: no_reset
flash        @0x0           # before/after: no_reset
(verify)                    # optional, also before/after: no_reset
power_cycle                 # cold-boot into the app
<drive + assert stages>     # whatever your app/test needs (see below)
```

Critical gotchas baked into this order:
- Keep `before`/`after: no_reset` on every esptool op between `enter_bootloader`
  and the `power_cycle` — a native-USB part drops off the bus if the ROM stub
  resets between steps.
- `launch_protomq` (before first flash), `start_serial_log` (before first
  power_cycle), and `print_boot_log` (after last power_cycle) are **auto-inserted**
  — don't add them unless you need explicit placement.
- **Exception — no-flash / no-secrets pipelines** (re-driving an already-flashed
  board: `power_cycle` + `verify_checkin`/injects only): with no secrets stage the
  broker is NOT auto-launched ("no secrets stage / launch_protomq → protomq will
  not be launched") and `verify_checkin` errors with "needs protomq running".
  Add an explicit `{"type": "launch_protomq"}` first. `params.firmware` is still
  required by the adapter even though nothing flashes it (verified live 2026-07-02).
- The controller **fills bench specifics itself**: the protomq broker host:port
  written into the DUT's secrets, the `msc_filter` (derived from the device's
  by-path serial), and the device wiring (`serial_port`, `solenoid_channel`,
  `flasher`, …). Don't pass them — keep the test device-agnostic.
- `power_cycle` drives by **detection, not timers**: it awaits the DUT's USB node
  disappearing then re-enumerating. A `WARNING: …did not re-enumerate` in the log
  means the rail/board is the suspect, not your test.
- `power_cycle` accepts **`reset_via: "esptool"`** — a soft reset that does
  **not** unmap the solenoid channel. Use it when a latched state must survive
  the reset (e.g. a held TCA9548A I2C mux channel — see hil-i2c-strands); a
  true solenoid cold-boot would drop the latch.
- **Board identity runs before the first erase/write, by itself** when the
  device record has a `mac` (`params.verify_identity`: `auto` default = enforce
  with a recorded MAC, else off; `enforce` / `observe` / `off`). The job reads
  the chip's MAC with `--baud 115200 --before <that stage's before> --after
  no_reset --no-stub read_mac` (no stub, so the chip stays in download mode;
  115200 so the ROM is still at the baud the next `no_reset` session opens at)
  and compares it with the record (a UART-bridge board is read with
  `--before default_reset`). **Native-USB ESP32-S2 (USB-OTG ROM): no read of
  its own** (it drops the board off USB, job 4d1ffabb): the MAC comes from
  `wipper_boot_out.txt` (read from the app's drive before the touch) or, failing that, from the write session's own connect output,
  checked right after it (a wrong board is then already written; the job
  stops before secrets / check-in). Don't add a stage for it. A mismatch is
  `wrong board at <port>: expected <mac>, saw <mac>`: state `error`, nothing
  written, power untouched. Treat it as infra (the bench is mis-cabled or the
  record is stale), never as a firmware verdict. To learn an unrecorded MAC
  from a job, set `verify_identity: "observe"`: logged + `identity.json` asset
  with the `PATCH` to record it.

### Native-USB ESP32-S2 / ESP32-S3 (the default when the board is one)

A device whose model / build target names an ESP32-S2 or ESP32-S3 (and whose
USB VID isn't a UART bridge) gets a native-USB cycle by default
(`adapters/esp_native_usb.py`). The rule: **`--before no_reset` on every esptool
step, `--after watchdog_reset` only on the LAST one** (the RTC-watchdog reboot
into the new firmware; RTS/DTR aren't wired to EN/IO0 on these boards).

```
# ESP32-S2 (ROM download over USB-OTG), e.g. the Metro ESP32-S2
enter_bootloader  entry: native_usb       # 1200-baud touch, mode read from sysfs
flash @0x0  erase_all: true  before: no_reset  after: watchdog_reset   # ONE session
power_cycle

# ESP32-S3 (ROM over USB-Serial/JTAG)
enter_bootloader  entry: native_usb
erase   before: no_reset  after: no_reset
flash   before: no_reset  after: no_reset
verify  before: no_reset  after: watchdog_reset   # the last esptool step
power_cycle
```

Why the S2 is one session: its ROM talks USB-OTG. Each esptool run loads the
flasher stub, and `--after no_reset` exits the stub back to the ROM, which
re-enumerates and drops download mode. The next run then finds the app again
("No serial data received", smoke 2026-12-09). `write_flash --erase-all` does
erase + write + esptool's own hash check ("Hash of data verified.") in one go, so
no separate `verify` session is needed.

- **Entry = 1200-baud touch** when firmware is running. The stage opens the CDC
  at 1200 and closes it (DTR drops). It then reads the USB device at the
  board's `hub_port_path` from the host's sysfs (no esptool session) to see where
  it landed: `303a:0002` = ROM download (ready), `303a:1001` = USB-Serial/JTAG
  (S3: esptool's probe confirms), mass storage with no CDC = TinyUF2, CDC = still
  the app. **The Metro ESP32-S2's WipperSnapper app lands in the ROM** (observed
  2026-12-09). If a board lands in **TinyUF2** there's no CDC for a second touch
  and esptool can't talk to it. Either flash a `.uf2` (`flasher: uf2-msc`) or map
  a BOOT strap: `bootsel_channel` = the solenoid on the BOOT button (the RP2
  BOOTSEL machinery), which cold-boots the board with BOOT held.
- **Do not send a separate `erase` stage to an ESP32-S2.** A standalone erase
  session blanks the chip and its end drops download mode, so the board reboots
  blank and leaves USB. Firmware-bench **folds** it for you: on an S2, `erase` +
  the next `flash` become one `flash` with `erase_all: true, before: no_reset,
  after: watchdog_reset`, and a `verify` right after it is dropped (the write is
  hash-verified, and a second session can't reach the ROM after the watchdog
  reset). The job log says so (`esp32s2: folded erase ...`). An S2 `erase` with
  no following `flash` is refused at job start. The generic CI stage lists
  (`hil-checkin-run.sh`, `ws_v2_suite.py`, `examples/mcp/*.json`) therefore work
  unchanged on an S2 and keep their per-step form on S3 / classic ESP32.
- **Blank board** (the host sees no USB device at the port): the entry first
  polls sysfs for ~15 s (a board just power-cycled, or an app mid-reboot, is
  briefly absent too). Still nothing: a touch can't work without an app. The
  stage fails with **"needs manual BOOT+RESET"** as a `DutLostError` (only that
  device is flagged unavailable; never a host wedge), or uses the BOOT strap if
  mapped (never on a hub-feed channel). If the host sees the ROM (`303a:0002`),
  it just flashes.
- **No `default_reset` after an erase** on these chips. A reset reboots a blank
  chip with GPIO0 high: no app, no USB, manual BOOT+RESET needed (what bricked
  the Metro in the smoke retry). Firmware-bench refuses such a pipeline at
  job start, before any esptool step runs: an esptool step after an erase whose
  `before` is `default_reset` / `usb_reset` **or omitted** (esptool's default is
  `default_reset`), or a separate erase whose `after` is explicitly
  `hard_reset` / `watchdog_reset` / `soft_reset`. Write `before: no_reset` /
  `after: no_reset` explicitly. Use
  `allow_reset_after_erase: true` on the stage only if you really mean it. The
  S2 recovery path never uses `default_reset` either.
- **Host-local**: esptool runs on the bench Pi that physically holds the board,
  by `/dev/serial/by-path/...` (same node for app and ROM), or by the tty under
  the USB location in sysfs before udev makes that link. arduino-ws jobs flash
  a native-USB **ESP32-S2** host-local instead of `pio upload` over USB/IP (its
  ROM loses download mode between sessions; bootloader at `0x1000`). An
  **ESP32-S3** keeps the plan's `flash_mode` (USB/IP `pio upload` works) unless
  `exec.native_usb_host_local: true` opts in to the host-local four-file layout
  (bootloader at `0x0`; not bench-verified yet). Both fall back to the plan's
  mode with `exec.native_usb_usbip: true`, on an esp-usbip-bridge host (no
  shell), or when the record has no `hub_port_path`. For an esp-usbip-bridge
  DUT in firmware-bench, the sysfs entry is skipped (the bridge's busid is not
  in the receiver's sysfs) and esptool's own ladder runs over the attachment
  (prefer `bridge_rescue`).
- **esptool spelling** follows the host's esptool. Firmware-bench asks it once
  per job (`esptool version`): v5 gets `no-reset` / `watchdog-reset` /
  `write-flash`, v4 the underscore names. Write stages with the underscore names
  either way. `params.esptool_cli: legacy|v5` pins it.
- The watchdog reset boots the new app straight away, before `start_serial_log`
  attaches (it is auto-inserted before the first `power_cycle`). The following
  `power_cycle` gives the boot log and the secrets-driven check-in a clean boot,
  so keep it.

### RP2040 / Pico (BOOTSEL + power sequencing)

No esptool 1200-touch here. Each Pico-class device carries a per-device
**`bootsel_channel`** (an MCP23017 solenoid channel physically pressing BOOTSEL;
bank B mirrors bank A power channels, default = power channel + 8) and
**`bootsel_inverted`** (polarity override — some attachments press on OFF).
Bootloader entry = hold BOOTSEL, power-cycle the bank-A channel, release —
the board re-enumerates as the `RPI-RP2` UF2 drive. The wiring lives in the
device record; the stages stay the same shape (`enter_bootloader` → flash →
`power_cycle`), the controller picks the mechanism from the device's `flasher`.

### SAMD51 / UF2 boards (PyPortal, Titano, …)

A default UF2-MSC cycle exists (`SAMD51_FLASH_STAGES` in
`adapters/bench_stages.py`): 1200-baud double-tap into the UF2 bootloader →
**erase the app region** (`bossac --erase` over SAM-BA CDC) → copy the `.uf2`
onto the bootloader MSC drive → `power_cycle`. The erase is NOT optional: a
copy that silently no-ops used to leave stale firmware reporting a false PASS.
A `bossac`-only variant (`SAMD51_BOSSAC_FLASH_STAGES`, Adafruit fork — Debian's
bossac has a broken SAMD51 write applet) flashes a `.bin` at `0x4000`.

## Driving the app under test

After the flash cycle, drive the running firmware with injection stages
(full table in hil-job-api):

- **`inject_protobuf`** — the generic app-poke: publish any BrokerToDevice
  message via the broker's `/api/echo`. If your app talks the broker protocol,
  this drives it without writing a new stage.
- **`inject_i2c_settings`** — Add-with-settings injector for I2C components:
  per-test `{label, name, address, mux_channel, types, settings}` entries, each
  (re)`Add`ed (Add replaces, so changing a setting is just another Add) and
  observed for readings AND rejected-setting errors. Logs
  `I2C_SETTINGS_VERDICT label=… status=ok|error|no_event readings={…} errors=[…]`
  per test. Needs protomq up + secrets pointing at it.
- **`inject_i2c_probe` / `inject_i2c_scan_v1`** — I2C presence checks.
- **`io_api_component` / `io_ws_publish` / `io_ws_expect`** — the same drives
  through the *real* IO stack, for `broker: staging` / `dev-lan` jobs only
  (protoMQ-only `inject_*` / `verify_checkin` are rejected there). Always put
  the action inside an `io_ws_expect` as its `step`, so the subscription exists
  before the reply can arrive: `checkin` around a `power_cycle` (captures the
  device key; `timeout_s` counts from before the step, so give it ~120),
  `i2cScanResults` around an `io_ws_publish` probe (default 5s, the IO UI's
  staging budget), `addComponent` / `modifyComponent` /
  `removeComponent` on `ws-r2b` around an `io_api_component`. Pair with
  `assert_serial` for the device side. Recipe and matching rules are in
  `docs/api.md` "Real IO stack stages".
- **Strand auto-inject** — a job whose `target.requires` includes
  `kind: i2c_strand` (matched by component capabilities or model short-names,
  case-insensitive) gets a **`select_i2c_strand` stage auto-prepended**, routing
  that strand's shared I2C bus to the matched DUT before your pipeline runs.
  See hil-i2c-strands. Pair with `power_cycle` `reset_via: esptool` if a reset
  mid-test must not drop the routed strand.

## Verdict contract lines

Stages emit grep-able lines; assert on these, not on prose:

| stage | verdict line | pass condition (typical) |
|---|---|---|
| `verify_checkin` | `CHECKIN_VERDICT ok=true\|false uid=…` | `ok=true` |
| `inject_i2c_settings` | `I2C_SETTINGS_VERDICT label=… status=…` | `status=ok` (or `error` when the setting is *meant* to be rejected) |
| `inject_pixelwrite` | `PIXELWRITE_VERDICT rebooted=true\|false …` | depends on build (A/B compares the two) |
| `capture_display` | `DISPLAY_CAPTURE_VERDICT saved=… exposure_us=…` | `saved=` a real path |
| `io_api_component` | `IO_API_VERDICT status=<http> key=<feed key> action=… ok=…` | `ok=true` (2xx, or `expect_status`) |
| `io_ws_expect` | `IO_WS_VERDICT matched=true\|false action=… topic=… elapsed_s=…` | `matched=true` |

`IO_INFRA_ERROR stage=… kind=auth|acl|throttle|network` means the IO stack
refused the request or was unreachable (bad key, broker ACL, rate limit). It is
infra, never a firmware verdict, and no `IO_*_VERDICT` line is emitted for it.

`verify_checkin` is a **WipperSnapper-shaped stage** (it watches the WS broker
check-in topics, v1 and v2 aware) — for a different app, assert on your own
serial/broker lines or add a stage (example C below).

`inject_pixelwrite` reboot detection races a **serial reset-banner** watcher
against **MQTT re-checkin** and takes whichever proves a reboot first — a crash
shows in serial within ~1–2s, long before the device can reconnect to re-checkin.
A WipperSnapper WiFi *re-scan* in the serial log is itself a reboot signal.

## Worked example: WipperSnapper check-in (one app's flow)

Everything below the flash cycle is WipperSnapper-specific: WS reads a
`secrets.json` from its USB-MSC FAT volume, joins WiFi, and checks in to the
broker. The generic lesson is the *sequencing*; the stages are the WS example.

```
enter_bootloader → erase → flash@0x0        # before/after: no_reset throughout
power_cycle                  # boot the app so the USB-MSC volume enumerates
write_secrets_msc            # drop secrets.json (msc_filter auto-derived;
                             #   secrets_extra: {...} deep-merges extra WS keys,
                             #   e.g. {"network_type_wifi": {"network_country": "GB"}})
power_cycle                  # reboot WITH secrets → connect WiFi + broker
verify_checkin | inject_…    # assert: it checked in / behaved as expected
```

- **A `power_cycle` MUST precede `write_secrets_msc`.** The MSC FAT volume only
  enumerates after the app boots; flashing with `after: no_reset` leaves the chip
  in the ROM stub, so without the cold-boot the volume never appears and secrets
  can't be written.
- **A second `power_cycle` after secrets** boots the app *with* the broker config
  so it checks in.

**Boards with no USB drive (LittleFS: Huzzah32, Feather ESP32 V2, QT Py ESP32
Pico, ESP32-C3 / C5 / C6).** WipperSnapper reads `/secrets.json` from LittleFS
there, so there is no MSC volume to write and no `power_cycle` before secrets.
You don't have to change an existing chain: `params.secrets_storage: auto`
(default) turns its `write_secrets_msc` into the form below for those boards
(`msc` pins the drive, `littlefs` forces LittleFS). Written out, it is:

```
enter_bootloader → erase                     # before/after: no_reset
flash@0x0  littlefs_secrets: true            # firmware + LittleFS image, ONE write_flash
(verify)                                     # checks the firmware
power_cycle → verify_checkin | inject_…
```

`littlefs_secrets` builds a LittleFS image holding the job's `secrets.json`
(same JSON as the MSC path, `secrets_extra` works too), places it at the board's
filesystem partition (offset from the firmware's own partition table at
0x8000, else the WS boards definition: `0x3D0000` / 128 KiB on 4 MB boards,
`0x670000` / 1.5 MiB on 8 MB ESP32s; override with `fs_offset`/`fs_size`) and
writes it as a second segment of the same `write_flash` (`0x0 fw.bin
<fs_offset> littlefs.bin`, one esptool session, nothing padded). A firmware
image that reaches into the partition is refused. Or write
it on its own after the firmware with `{"type": "write_secrets_littlefs",
"before": "no_reset", "after": "no_reset"}` (UART-bridge boards; refused on a
native-USB S2, which loses download mode between sessions). The image is
deleted from the bench host when the pipeline ends; the `littlefs-secrets.json`
asset shows the partition and the masked secrets. A FireBeetle C5 or any board
the WS boards repo lacks needs a merged image with a partition table (or
`fs_offset`/`fs_size`).

The full smoke-test job (the default lightweight gate — proves flash → secrets →
WiFi → broker without injecting anything; cheap, short window):

```jsonc
{ "target": { "device": { "id": "<device>" }, "pool": "public" },
  "script": "firmware-bench",
  "params": { "firmware": { "path": "<uploaded path>", "offset": "0x0" },
    "window_minutes": 3,
    "stages": [ {"type":"enter_bootloader"}, {"type":"erase","before":"no_reset","after":"no_reset"},
      {"type":"flash","offset":"0x0","before":"no_reset","after":"no_reset"},
      {"type":"power_cycle"}, {"type":"write_secrets_msc"}, {"type":"power_cycle"},
      {"type":"verify_checkin"} ] },
  "secrets": { "IO_USERNAME":"…","IO_KEY":"…","WIFI_SSID":"…","WIFI_PASSWORD":"…" } }
```
Assert: `CHECKIN_VERDICT ok=true`.

### Variant B: signal regression (crash vs graceful)

Swap the final stage to `inject_pixelwrite` (pin/color opts). Assert on
`PIXELWRITE_VERDICT`. To compare a release vs a PR build, use the
**hil-firmware-compare** skill (it owns the low/high contract + the A/B summary).

### Variant C: a new signal / behaviour

Add a new stage to `STAGE_HANDLERS` in `adapters/bench_stages.py` (extend the
registry — don't edit the orchestrator), give it a `XXX_VERDICT` line, and assert
on it. New encoders go in `adapters/ws_signal_inject.py`. Check `inject_protobuf`
first — a one-off broker message often doesn't need a new stage.

## Visual verification (camera / ROI)

When a DUT drives a display, assert on what's on screen, not just serial. The
controller crops the DUT's display region from its bench camera:

```bash
# Sharp crop of the device's display, scaled from the calibrated ROI frame:
curl -H "Authorization: Bearer $TOK" \
  "$BASE/v1/devices/$DEVICE/camera/snapshot?res=full&pad=0.05" -o shot.jpg
```

- The ROI is **frame-relative** (`roi_frame_*`), so `res=full` returns a crisp
  sensor-native crop regardless of which frame it was drawn on; `res=warm`
  (default) is the fast low-res path. See [api.md](../../docs/api.md#cameras--rois).
- An eInk/TFT full refresh is slow (~15–20 s) and `res=full` reconfigures the
  camera to a 16 MP still — **don't poll it in a tight loop** (it wedges weak Pis
  like a Zero 2 W). Capture one-shot, ideally driven by a serial "demo done" line,
  and validate *after* the refresh settles rather than racing the live stream.

### Bright self-lit panels (TFT) — use the `capture_display` stage

The `snapshot?res=full` crop above runs the camera on **auto-exposure**, which a
bright self-lit TFT on an otherwise dark bench crushes to near-black (the panel
is a small bright region in a mostly-dark frame). For a readable proof, add a
**`capture_display` stage** to the job instead — it pins a manual exposure, locks
the autofocus-converged dioptre (continuous AF drifts mid-grab and blurs text),
crops the device ROI, and white-patch white-balances off the lit text (the
camera-server ignores `awb`/`colour_gains`, so WB is post-only):

```jsonc
{ "type": "capture_display", "camera_url": "http://rpi-hil006:8080/",
  "exposure_us": 32000, "gain": 3.0,          // 6000/1.0 is near-black on a dark bench
  "roi": [1270, 770, 235, 135, 2304, 1296],   // x,y,w,h,frame_w,frame_h — scaled to the 4608 full frame
  "out": "/tmp/hil-display-capture.jpg" }      // pair with params.collect_artifacts
```

Emits `DISPLAY_CAPTURE_VERDICT saved=… exposure_us=… focus=… wb=yes`. Defaults:
exposure 32000 µs, gain 3.0, `autofocus`+`focus_lock` on, `white_balance` on.
Gotcha: `?full=1` returns the sensor-native frame, 2× the warm one
(4608×2592 vs 2304×1296 on imx708, 4656×3496 vs 2328×1748 on imx519). The
stage scales by `roi_frame_*`, so always include the frame size in the ROI.
A **backlit** character LCD is the opposite case: a full-res AE still blows it
out to white (250 ms / gain 6). Its readable AE warm frame ran at ~33 ms /
gain 6, and 1.5 ms / gain 1 is near-black, so start from the `32000`/`3.0`
default. If crops look identical
across exposures, the camera host predates the 2026-12-10 verified-exposure fix
(no `X-Exposure-Us` header on `?full=1`); see
[hil-camera-proof](../hil-camera-proof/SKILL.md).

## Wiring a test into the CI test array

`hil-test-suite.yml` runs an **array of tests**, each its own driver script,
each reported individually in one sticky PR comment:

- The workflow writes the comment marker (`<!-- hil-test-suite -->`) + the `##`
  header **once** in an `Init PR summary` step. Each driver **appends its own
  `### <name>` section** (table) to `hil-out/comment.md` — it must NOT write the
  marker or truncate the file.
- Each driver writes per-test assets to `hil-out/` prefixed by test + side
  (e.g. `${target}-checkin-serial.log`, `${target}-low-flash.log`); they all go
  up in the single `hil-assets` artifact.
- Test steps run with `if: always()` so one failing test still lets the others
  run and report; the job still fails if any test's script `exit`s non-zero.
- Name a regression test after its issue (e.g. "pixelWrite regression (#926)").
- **Poll on a wall-clock deadline, not a fixed iteration count** — firmware-bench
  floods `serial` events so each `/wait` returns instantly; a fixed loop exhausts
  before the ~6-8min pipeline finishes. Break as soon as the `*_VERDICT` line
  appears. Keep `window_minutes` small (≈1) so a finished job frees the device
  for the next test instead of holding it.

Add a test = add a driver script + a `HIL test: <name>` step. The check-in
smoke test (`hil-checkin-run.sh`) and the pixelWrite A/B (`hil-pixelwrite-run.sh`)
are the worked examples.

## Timeouts

- `timeouts.total_s` — hard ceiling for non-interactive scripts; **not** applied
  to `firmware-bench` (its lease/`window_minutes` owns the deadline).
- `params.window_minutes` — how long the device is held after the pipeline. Keep
  it small (≈3) for a quick test; larger only if a human will interact.
- A generous *job* deadline (≈30 min) is deliberate so a slow reboot/checkin
  isn't missed; tighten to ≈5 min for smoke tests that don't build firmware.
- Per-stage: `checkin_timeout_s` (120), `observe_s` (30, reboot watch),
  `disappear_timeout_s`/`reappear_timeout_s` (10/30, power_cycle; a DUT
  that does not stay gone `absent_confirm_s` (4) after the OFF fails the
  stage as infra unless `require_power_drop: false` on the stage or device),
  `observe_s` (12) per `inject_i2c_settings` test.

## Rules

- **Never put secret values in a committed file.** Pass `IO_*` / `WIFI_*` from the
  environment at submit time.
- **Never simulate hardware.** A target that won't run is skipped + reported via
  `GET /v1/targets`, never faked.
- **Never filter USB by VID/PID** (a DUT changes VID across modes) — match by
  by-id/by-path/iSerial/label.
- Don't add `launch_protomq`/`start_serial_log`/`print_boot_log` manually unless
  you need explicit placement; they're auto-inserted.
- Assert on the **verdict lines**, and on the **finished** captured logs where you
  can, not the racing live stream.


## MCP PR tests with updated protobufs

For the ready Tachyon MCP connection and provider configs, see
`examples/mcp/configs/README.md`. `examples/mcp/pr1014-i2c.json` is a real MCU
recipe using the rpi-hil006 solenoid hub (not rpi-displays), a firmware SHA-256,
and `params.protobuf_ref` pinned to a full commit SHA. ProtoMQ is cloned and
rebuilt with `npm run import-protos` per job; inspect `BUILD_SOURCE` and
`PROTOBUF_IMPORT_VERDICT` in proof logs. The related params are `protomq_ref`,
`protomq_repo`, `protobuf_repo` and `protomq_script` (see `docs/api.md`
"protoMQ and protobuf refs"). Match `protobuf_ref` to the firmware's
`src/protos/VERSION`; `api-v2` changes the display wire layout between
alpha.1, #235, #246 and #247.

For `inject_i2c_probe`, current api-v2 uses string pin names, e.g. `"D40"` and
`"D41"` for QT Py S3 STEMMA. Legacy pre-alignment firmware uses integer `40`
and `41`. Do not cast named pins to integers: their protobuf wire types differ.
The stage now fails if a scan receives no Probed reply. Confirm actual found
addresses, not only the terminal job state. Discover strand routes from the
live DB; the tested QT Py route was muxA channel 2, with on-strand TCA9548 at 0x77.
The initial `scan=bus` does not reset a powered TCA9548: a channel retained
from an earlier job may expose downstream devices. Report it as the initial bus
state, not guaranteed direct-only wiring. Explicit `scan=chN` selects channel N.


Use `inject_protobuf.payload_json` for current-schema component Add/Modify tests.
It encodes against the per-job imported schema, accepts enum names or numbers,
and rejects invalid values before publication. The legacy `inject_i2c_settings`
wire builder targets older firmware; prefer the generic JSON path for current
api-v2. See `examples/mcp/pr1014-i2c-modify.json` for an observable BME280
`sea_level_pressure` setting change checked against actual pressure/altitude
events, and `docs/mcp-pr1014-validation-2026-10-14.md` for evidence and limitations.
