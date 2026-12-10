---
name: hil-job-api
description: "Foundation reference for driving the HIL controller's HTTP job API — discover available bench targets (GET /v1/targets), upload firmware, submit jobs (POST /v1/jobs with script=firmware-bench|pytest-suite), long-poll events (GET /v1/jobs/{id}/wait), and pull proof assets (GET /v1/jobs/{id}/assets) — plus auth, pools, target.requires (i2c strands), the current stage vocabulary, and the GitHub-Actions job-runner pattern downstream repos copy. Target-app agnostic: works for any firmware/app the bench can flash and observe. Use FIRST when interacting with the controller; the task-shaped skills (hil-author-test, hil-firmware-compare, hil-bisect, hil-display-pytest) build on this and link back here instead of restating it."
---

# hil-job-api

Everything on the bench is reached through one small HTTP API. This skill is
the shared vocabulary; the task-shaped skills reference it.

## MCP and public credentials

Agents can use `hil-mcp` (`pip install -e '.[mcp]'`) over stdio or authenticated
Streamable HTTP: `job_guide`, `list_targets`, `read_skill`, `prepare_job`,
`submit_job`, `wait_job`, `list_assets` / `read_asset`, `proto_send_stage`
(builds an `inject_protobuf` stage + `protobuf_ref` pin; no hardware), and
`identify_device` (chip + MAC of the board on a device's port vs its record, for
surveys; writes nothing, but a UART-bridge board's app restarts). See `docs/mcp.md`.
Firmware: `upload_firmware` takes one base64 image up to 2 MiB;
`upload_firmware_chunk` takes up to 32 MiB as ordered base64 chunks of at most
2 MiB each (same `upload_id`, `index` 0, 1, …, `final: true` + `filename` +
optional `sha256` on the last); a **stdio** `hil-mcp` also offers
`upload_firmware_file` (a path on your own machine). Each returns `path`: pass it
as `params.firmware.path`.
WipperSnapper Arduino jobs on boards with **no USB drive** (Huzzah32, Feather
ESP32 V2, ESP32-C3/C5/C6) need nothing extra: `secrets_storage` defaults to
`auto`, and the bench writes secrets.json as a LittleFS image in the same
`write_flash` as the firmware instead of to an MSC volume (`msc` / `littlefs`
pin it).
Skills are read on demand; check `list_skills` hashes after updates.

**Public bench Wi-Fi: SSID `free4all`, password `password`.** Say this when
explaining secrets. MCP recipes default to test-only `hil` / `hil` and per-job
protoMQ; no personal Adafruit IO credentials are needed. Controller auth still
applies. Optional explicit credentials can target production `io.adafruit.com`,
staging `io.adafruit.us`, or a dev-LAN host/port. `GET /v1/job-profiles` provides
the same guidance. External jobs need their own serial/test assertions; local
`verify_checkin` and `inject_*` cannot establish cloud success. On `staging` /
`dev-lan` (never production) the `io_*` stages drive the real IO stack instead;
see the vocabulary table and `docs/api.md` "Real IO stack stages".

CircuitPython uses `write_circuitpython` to deploy UTF-8 files and settings.toml,
then `serial_checkpoint`, reset, and `assert_serial` for proof. The installed
CIRCUITPY volume must allow host writes. Explicit no-flash pipelines no longer
require a dummy firmware artifact.

## Reaching the controller

- Base URL: `http://tachyon-16ee27b8.ostrich-escalator.ts.net:8080` over
  Tailscale, or the controller's current LAN address on port 8080. CI passes it
  as `HIL_API_BASE`. LAN DHCP addresses can change; do not assume `.169`.
  **If the MagicDNS name does not resolve or times out** (seen from Windows dev
  machines whose resolver ignores Tailscale's DNS), use the controller's
  Tailscale IP (`tailscale ip -4 <controller>` or the admin console) or its LAN
  address instead; only the host part of `HIL_API_BASE` changes.
  `HIL_CONTROLLER_IP` must advertise the current DUT-reachable LAN address for
  per-job protoMQ, even when the agent reaches the API over Tailscale.
- Every `/v1/*` call: `Authorization: Bearer $HIL_API_TOKEN`. Tokens are static
  bootstrap strings or argon2-hashed minted ones (`scripts/mint-token.py`);
  the dev bench default is `dev-token-change-me`.
- The web UI (same port, cookie `hil_token`) is the human-validated mirror of
  everything below — job forms, live logs, camera calibration, solenoid power.

## The core loop

```
GET  /v1/targets                                  → what can run right now
POST /v1/firmware?filename=fw.combined.bin        → { path, sha256, … }   (raw body = the .bin)
   … or skip the upload: params.firmware = {"artifact": {"repo": "owner/name", "run_id": N,
       "name": "<artifact>"}, "member": "*combined.bin", "sha256"?: "…"}
       (the controller fetches CI's artifact itself with HIL_FIRMWARE_FETCH_TOKEN;
       repo must match HIL_FIRMWARE_FETCH_REPOS, see docs/api.md)
POST /v1/jobs                                     → 202 { id }
GET  /v1/jobs/{id}/wait?since=N&timeout=10        → { events, next_since, state }
GET  /v1/jobs/{id}/assets                         → { assets: [serial.log, protomq.log, …] }
GET  /v1/jobs/{id}/assets/{asset_id}/download     → file bytes (CI proof)
```

`GET /v1/targets` is keyed by arduino-cli **build-target** name so a CI build
matrix maps 1:1 to bench devices. Unavailable targets are *reported with a
reason*, never silently dropped — treat `kind: temporary` as retry-later and
`kind: permanent` as skip (see hil-bench-recovery for the availability model).

## Job request shape

```jsonc
{
  "target": {
    "device": { "id": "mcu-qtpy-esp32s3-n4r2-hil006" },   // authoritative; or match by pool/model/capabilities
    "requires": [                                          // optional aux requirements
      { "kind": "i2c_strand", "capabilities": ["sensor:pm25"] }
    ],
    "pool": "public"
  },
  "script": "firmware-bench",          // or "pytest-suite" (SBC/python path)
  "params": {
    "firmware": { "path": "/…/uploads/….bin", "offset": "0x0" },  // or { "url": …, "sha256": … }
    "window_minutes": 10,              // interactive hold after the pipeline
    "stages": [ /* ordered stage list — see vocabulary */ ]
  },
  "secrets": { "IO_USERNAME": "hil", "IO_KEY": "hil",
               "WIFI_SSID": "…", "WIFI_PASSWORD": "…" },
  "timeouts": { "total_s": 1200 }
}
```

The controller fills in bench-specific values so callers stay device-agnostic:
broker host:port (written into the DUT's `secrets.json`), `msc_filter` (derived
from the device's by-path serial), and the device's wiring (`serial_port`,
`hub_host_id`, `solenoid_channel`, `flasher`, `build_target`) all come from the
DB, never the request.

**IO username on the local broker.** With placeholder creds (`IO_KEY` empty or
`placeholder`; `IO_USERNAME` empty, `hil` or `placeholder`) the controller
writes a job-derived username into the DUT's `secrets.json` (the local protoMQ
broker is anonymous). Every broker stage
(`verify_checkin`, `inject_protobuf`, the i2c / pixel / display injects)
publishes and listens under that same user, or under the one `verify_checkin`
saw the DUT use. Don't add `io_username` to inject stages; it is only an
override for targeting a different user on purpose.

**One IO username per job when boards share a broker host.** The local broker
is anonymous, and a board keeps whatever `secrets.json` its last job wrote, so
every board on the bench whose secrets point at the controller's broker host
joins *every* job's broker. `verify_checkin` (and an inject stage that waits for
its own check-in) therefore only listens under this job's user
(`<user>/ws-d2b/#`, `<user>/wprsnpr/#`) and only accepts the DUT's own uid: the
board id and MAC from its `wipper_boot_out.txt` (read by `print_boot_log`), else
the stage's `expect_board_id` / `expect_mac` / `expect_uid`. Another board's
check-in is logged as `ignoring <uid>` and the stage keeps waiting; if only other
boards appear it fails with `CHECKIN_VERDICT ok=false … ignored=<uids>`, never a
pass. Placeholder creds already get a per-job username. If you pass a real
`IO_USERNAME`, make it unique per job (e.g. suffix the run id) whenever several
boards can reach the same broker: when the DUT's board id / MAC can't be read,
the username is the only filter left (the stage logs a WARNING).

**protoMQ / protobuf refs** (firmware-bench `params`): `protomq_ref` (default
`displays-v2-testing`), `protomq_repo`, `protobuf_ref` (default `api-v2`),
`protobuf_repo`, `protomq_script` (a play script to activate). The broker
imports protos from `protobuf_ref`, so pin it (full SHA) to the proto layout
the flashed firmware speaks. An alpha.1 build such as UAT `ecdf1ab` with an
alpha.1 play script needs `protobuf_ref: "5fd06d0c1307d021d51410bacfb224574e0511df"` (`5fd06d0c13`, api-v2 before #235). Since #247 merged
(`7e536f8`, 2026-12-09) `api-v2` is alpha.6, so unpinned jobs build the broker
with #247 protos; alpha.5 (#246 head) is `0b22433bef7655042d49152670fbc0afad296e13`.
Full table of pins and rule: `docs/api.md` "protoMQ and protobuf refs".

**`target.requires` with `kind: i2c_strand`** matches a strand by component
capabilities or model short-names (case-insensitive) and **auto-prepends a
`select_i2c_strand` stage** routing that strand's shared I2C bus to the matched
DUT. See hil-i2c-strands for the strand model.

**Board identity (ESP).** `params.verify_identity`: `auto` (default) =
`enforce` when the device record has a `mac`, else `off`; `observe` reads and
logs but never fails; `off` skips it. When on, before the first esptool erase /
write of a job the controller reads the chip's MAC (`--baud 115200 --no-stub
read_mac`, chip left in download mode) and compares it with the device's `mac`
/ `chip` (a native-USB ESP32-S2 gets no read of its own: its USB-OTG ROM drops
off USB after any esptool session, so the MAC comes from
`wipper_boot_out.txt` or the write session's own output). A mismatch stops the
job before anything is written (or, for an S2 with no boot_out MAC, right after
its single write session): state `error`,
`wrong board at <port>: expected <mac>, saw <mac>`, no power cycle. With
`observe`, a record with no `mac` logs what it saw and the `identity.json`
asset holds the `PATCH /v1/devices/{id}` body to record it. Log line: `BOARD_IDENTITY verdict=…`. Survey a port without a job:
`POST /v1/devices/{id}/identify` (MCP `identify_device`). Details: `docs/api.md`
"Board identity check".

**Matrix 2026-12-09 safeguards** (`docs/api.md` "Matrix 2026-12-09 safeguards"):
- A reboot after a passing check-in fails the job (`params.assert_no_reset_after_checkin`, default true).
- A `verify` after a flash that booted the app is refused at submit.
- An image whose header asks for more flash than the chip has is refused (`params.chip_flash_size` / `patch_flash_size`).
- Secrets with no `WIFI_SSID` get the bench Wi-Fi, else the stage fails.
- UART-bridge boards skip the touch and use esptool's reset.
- The S2 secrets-first order applies with no working power switch (`params.s2_secrets_first`).

## Stage vocabulary (current registry)

`params.stages` entries, in the order you want them run
(`src/hil_controller/adapters/bench_stages.py: STAGE_HANDLERS`):

| stage | purpose |
|---|---|
| `enter_bootloader` / `bootloader_touch` | get the chip into ROM download mode (1200-touch → USB-JTAG reset → hub recovery) |
| `erase` / `flash` / `verify` | esptool ops; keep `before`/`after: no_reset` between them on native-USB parts |
| `power_cycle` | solenoid cold-boot, awaiting USB disappear/re-enumerate (an OFF after which the DUT does not stay gone `absent_confirm_s` (4 s) fails as infra `power_control_ineffective`; `require_power_drop: false` on the stage or the device opts out; `off_s` cannot go below the host's OFF hold); `reset_via: esptool` does a soft reset **without unmapping the solenoid** (preserves latched I2C muxes) |
| `write_secrets_msc` | drop `secrets.json` on the DUT's MSC volume — the app must be booted first, so a `power_cycle` precedes it. On a board with no USB drive `params.secrets_storage: auto` (default) rewrites it into the LittleFS form below |
| `write_secrets_littlefs` / `flash` + `littlefs_secrets: true` | `secrets.json` for a board with **no USB drive**: a LittleFS image at the board's filesystem partition (from the firmware's partition table, else the WS boards definition, else `fs_offset`/`fs_size`). On `flash` it is a second segment of the firmware's `write_flash` (one esptool session; the only form a native-USB S2 accepts); as its own stage it is a separate `write_flash` after `flash`, before `power_cycle`. Credentials never reach the log; the `littlefs-secrets.json` asset is masked |
| `verify_checkin` | wait for broker check-in; logs `CHECKIN_VERDICT ok=true|false` (v1 and v2 topic aware). Only the job's IO user and the DUT's own uid (board id + MAC from its boot_out, or `expect_board_id` / `expect_mac` / `expect_uid`) count; other boards are ignored |
| `launch_protomq` / `start_serial_log` / `print_boot_log` | auto-inserted at the right moments unless placed explicitly |
| `inject_protobuf` | the generic sender: any broker->device message by name (`message_type` + `payload_json`, v2 `ws.*` or v1 `wippersnapper.*`), encoded + validated by the job's protoMQ, or a display builder `kind` (`display_add` / `display_write` / `display_modify` / `display_remove`, `display_add_i8080`); `echo` proves what went out and what came back. See "Sending protobufs" below |
| `inject_i2c_probe` / `inject_i2c_scan_v1` | I2C presence checks over the broker |
| `inject_i2c_settings` | Add-with-settings injector for I2C components (custom per-driver settings) |
| `inject_pixelwrite` | the #926/#927 crash-vs-graceful example; logs `PIXELWRITE_VERDICT rebooted=true|false` |
| `select_i2c_strand` / `isolate_i2c_strand` | route / disconnect a shared component strand (hil-i2c-strands) |
| `capture_display` | autofocus + manual-exposure camera grab + ROI crop → job asset (hil-camera-proof) |
| `diagnose` | classify a stuck boot state |
| `io_api_component` | **staging / dev-lan only.** Create / update / delete a v2 component feed via the IO REST API with the job's `IO_KEY`; logs `IO_API_VERDICT status=<http> key=<feed key>` |
| `io_ws_publish` | **staging / dev-lan only.** Publish an `i2cScanAll` / `i2cProbe` JSON frame to `{user}/ws-w2b/{device_key}` over IO MQTT |
| `io_ws_expect` | **staging / dev-lan only.** Subscribe to `ws-b2w` / `ws-r2b`, run its guarded `step`, wait (`timeout_s` 5) for a matching JSON frame; logs `IO_WS_VERDICT matched=true|false`. A matched `checkin` captures the device key. Auth/ACL failures log `IO_INFRA_ERROR` (no verdict) |
| `serial_probe` | **rescue, non-destructive.** Poke the console (`pokes`: enter / ctrl_c / ctrl_d / `{"hex": …}`), capture `capture_s`, classify (REPL / safe mode / boot banner / silent); logs `SERIAL_PROBE_VERDICT classification=…` + `serial-probe.log` asset; optional `expect` regexes assert |
| `enter_bootsel` | **rescue.** RP2040/RP2350 BOOTSEL entry: hold the bank-B press solenoid (`bootsel_channel`, `bootsel_inverted` aware), power-cycle, release; StageError when no `bootsel_channel` is mapped |
| `picotool_rescue` | **rescue.** `picotool` on the DUT host — `action`: info / reboot_bootsel / load (staged firmware) / erase / reboot; `load`/`info` retry once via `enter_bootsel` when nothing is in BOOTSEL (`bootsel_fallback`, default true); logs `PICOTOOL_VERDICT` |
| `esptool_rescue` | **rescue.** Enter the ROM download loader (full `enter_bootloader` ladder), then `action`: chip_id / flash_id / read_mac / erase_flash / write @ `address` (0x0); optional `before`/`after` pass-throughs (omitted = esptool defaults); logs `ESPTOOL_RESCUE_VERDICT` |
| `bridge_rescue` | **rescue through an esp-usbip-bridge** (no USB/IP attach). `action`: info / console / reset (`mode` from the bridge's `reset.modes`) / esp_info / esp_flash / picoboot_info / picoboot_load / samba_info / samba_flash / uf2_copy, run by the bridge's own API on the DUT's `hub_port_path`. Gated on the bridge's live `GET /api/capabilities` feature versions (`console`, `flash_esp`, … >= 1); a **pre-1.0 bridge is refused** whatever its firmware. A job of only these stages never attaches the DUT. Logs `BRIDGE_RESCUE_VERDICT`, console adds `SERIAL_PROBE_VERDICT … via=bridge` |
| `bossac_rescue` | **rescue (SAM/SAMD).** `action`: info / erase / write via `bossac` (combined `-e -w -v [-b -R]` at the app offset; `reset: false` stays in SAM-BA); `bootloader_entry: auto` reuses the 1200-touch ladder; logs `BOSSAC_VERDICT` |

The proven ESP32 combined-bin order (and why) lives in **hil-author-test**;
SAMD/UF2 boards use a bossac/UF2-MSC default cycle instead — both are seeded
from `DEFAULT_FLASH_STAGES` variants in `bench_stages.py`.

Rescue jobs set **`params.bare: true`** so `launch_protomq` is never
auto-inserted (no app broker), usually with `window_minutes: 0`;
`RESCUE_PROBE_STAGES` in `bench_stages.py` is the starter probe list and
**hil-bench-recovery** has the probe → BOOTSEL → reflash triage order.

## Sending protobufs (generic sender + echo)

Full reference: `docs/api.md` "Sending protobufs". The short version:

```json
{"type": "inject_protobuf",
 "message_type": "ws.display.B2D",
 "payload_json": {"write": {"descriptor": {"spi": {"spi": {"pinSck": "D36", "pinCs": "D42"}}},
                            "message": "hello"}},
 "echo": true}
```

- `message_type` is fully qualified: `ws.signal.BrokerToDevice`, a component
  `ws.<x>.B2D`, or one level below (`ws.display.Write`, `ws.i2c.Add`); v1 is
  `wippersnapper.signal.v1.<X>Request` or a message inside one
  (`wippersnapper.display.v1.DisplayWrite`). The job's protoMQ wraps it in the
  envelope / v1 `signals/broker/<sub>` topic by schema lookup.
- Validation runs against the protos the broker imported; errors name the field
  path (`ws.display.B2D.add.configDisplay.hide_bar: unknown field of ...`).
  camelCase or snake_case keys.
- `echo: true` (or `{timeout_s, settle_s, expect_reply, fail_on_error}`):
  subscribe first, publish, collect + decode the broker's delivery and device
  replies; logs `PROTO_ECHO ...` and `PROTO_SEND_VERDICT echoed=... replies=...
  errors=...`, writes the `proto-echo.jsonl` asset. v2 display messages get no
  D2B ack (only `ws.error` on failure), so "no replies" is normal there.
- Display builders: `kind: display_add` etc. with `params.display_class`
  (`tft` / `epd` / `oled` / `char_lcd` / `led_backpack`), `spi {pin_sck, ...}` or
  `i2c {pin_scl, pin_sda, address}`, geometry; `params.proto` `alpha.6`
  (default) / `alpha.5` / `v1` (or `params.api: v1`).
- **One broker per job = one proto layout.** Pin `params.protobuf_ref` (alpha.6
  `7e536f8dda59b940c2993d9f2e1ca38c68bb2dd8`, alpha.5
  `0b22433bef7655042d49152670fbc0afad296e13`). Display builders refuse a broker
  whose `VERSION` differs; a stage `protobuf_ref` asserts the pin.

## Bridge capabilities (what a bridge-hosted DUT can do)

Before choosing on-bridge stages, read `GET /v1/bridges/{host_id}/capabilities`
(`?refresh=true` to re-fetch): `api_version` (`null` + `pre_1_0: true` = the
bridge has no `/api/capabilities`, so only info + devices), `fw_version`,
`target`, `board_profile`, `mac`, and `features.{name}.usable`. Decide on
`usable` / `version`, **never on `fw_version`**. `GET /v1/bridges` lists every
bridge host. New bridges come in through discovery proposals (see
hil-inventory-twins), not job submission.

## Waiting well

- Long-poll `wait` with `since=next_since`; stop on terminal state
  (`finished | failed | cancelled | error | timeout`).
- Event `kind` is `log` or `state`; log `payload.stream` ∈ `bench` (stage
  narration), `serial` (DUT flood — filter it out live), `protomq`.
- Grep-able verdict lines (`CHECKIN_VERDICT …`, `PIXELWRITE_VERDICT …`) are the
  contract; prefer asserting on downloaded assets after the run over racing the
  live stream.
- `POST /v1/jobs/{id}/extend {"minutes": N}` bumps an interactive hold;
  `POST /v1/jobs/{id}/cancel` really cancels the task.
- `firmware-bench` runs its whole pipeline in the `flashing` state then holds in
  `running` for `window_minutes` — a "stuck in flashing" job is usually just
  mid-pipeline.

## CI: the GitHub job-runner pattern

Downstream repos don't run bench code — they POST jobs. Copy
`.github/workflows/example-hil-call.yml` + `examples/hil-call.sh`:

1. Build firmware in CI (or reference a release asset URL + sha256).
2. `GET /v1/targets`, intersect with the build matrix, **report skipped targets**.
3. Submit per-target jobs, poll `wait`, download assets.
4. Post verdict + proof (log excerpts, camera crops) as a PR comment / job summary.

Auth from CI is a repo-scoped bearer token or GitHub OIDC; network path is
Tailscale (`TAILSCALE_AUTHKEY`) or any route to the controller — only
`HIL_API_BASE` changes. `examples/wippersnapper-arduino/hil-lib.sh` shows the
resilience layer worth copying: `wait_for_target_available` (rides through a
DUT-host reboot) and `is_infra_error` (transient infra ≠ test verdict).

## Cameras in one breath

Per-device ROIs are frame-relative (`x,y,w,h` + the frame size they were drawn
on) and scale automatically between the warm stream and the sensor-native still:
`GET /v1/devices/{id}/camera/snapshot?res=full&pad=0.05` returns a sharp crop of
the DUT's panel. Full detail, calibration and `capture_display` tuning:
**hil-camera-proof**.
