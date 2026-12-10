# HIL controller HTTP API

For OpenAI, Claude, and Gemini MCP clients see [MCP](mcp.md).
Authenticated `GET /v1/job-profiles` describes recipe inputs and public defaults:
Wi-Fi **`free4all` / `password`**, protoMQ **`hil` / `hil`**. Optional explicit
credentials can target production (`io.adafruit.com`), staging (`io.adafruit.us`),
or dev-LAN. Raw jobs still use the existing shape; MCP builds recipes over it.

The controller exposes a small HTTP API (FastAPI) that a test script or CI job
uses to run firmware on real hardware and pull back proof. This documents the
endpoints a **test author** needs; the web UI and inventory/topology endpoints
are covered in [`ARCHITECTURE.md`](ARCHITECTURE.md), and [`web-ui.md`](web-ui.md)
maps every operator page to the endpoint that returns the same data
(including `GET /v1/topology/drift`: what a restart would revert;
`POST /v1/topology/save`: write the live DB back into the seed file; and
`PATCH /v1/devices/{id}`: partial device update).

Base URL (over Tailscale): `http://tachyon-16ee27b8.ostrich-escalator.ts.net:8080`
(`192.168.1.169:8080` on the LAN). All `/v1/*` calls require a bearer token:

```
Authorization: Bearer $HIL_API_TOKEN
```

> **The controller fills in bench-specific values** so callers stay
> device-agnostic: the protomq broker host:port (written into the DUT's
> `secrets.json`) and the MSC `msc_filter` (derived from the device's by-path
> serial) are supplied controller-side — a caller never passes them. Same idea
> as device wiring: `serial_port` / `hub` / `solenoid_channel` come from the DB,
> not the request.

---

## Quick path: run a firmware test

```
POST /v1/firmware?filename=fw.combined.bin   (raw body)   → { id, path, sha256, ... }
POST /v1/jobs                                 (job JSON)   → { id }
GET  /v1/jobs/{id}/wait?since=N&timeout=10                 → { events, next_since, state }
GET  /v1/jobs/{id}/assets                                  → { assets: [...] }
GET  /v1/jobs/{id}/assets/{asset_id}/download             → file bytes
```

---

## Endpoints

### `GET /v1/targets` — availability matrix

What the bench can run *right now*, keyed by the arduino-cli **build-target**
name so a CI matrix maps 1:1 to its build artifacts. Skipped targets are
reported (never silently dropped). See [`device-availability.md`](device-availability.md).

```json
{ "targets": [
  { "target": "qtpy_esp32s3_n4r2", "device_id": "mcu-…", "available": true,
    "status": "available", "kind": null, "reason": null },
  { "target": "metro_esp32s2", "available": false, "status": "unavailable",
    "kind": "permanent", "reason": "not wired to bench" }
]}
```

### `POST /v1/firmware?filename=<name>` — upload firmware

Raw request body = the `.bin`. Stores it controller-side and records a tracked
`kind='firmware'` asset (purged after `HIL_FIRMWARE_PURGE_DAYS`, default 7).
Returns `{ id, filename, path, size_bytes, sha256 }`. Pass the returned `path`
as `params.firmware.path` in the job. (Alternatively a job may set
`params.firmware.url` + optional `sha256` and the controller downloads it.)

A job can also name a **GitHub Actions artifact**, which the controller fetches
with its own token (`HIL_FIRMWARE_FETCH_TOKEN`, `actions:read` on the repo), so
the bench flashes exactly the bytes CI built:

```json
"firmware": {
  "artifact": {"repo": "adafruit/Adafruit_Wippersnapper_Arduino", "run_id": 123456789,
               "name": "build-esp32s3"},
  "member": "*combined.bin",
  "sha256": "<optional: sha256 of the extracted member>"
}
```

The controller lists the run's artifacts, takes the unexpired one with that
exact name, downloads its zip and extracts `member` (default `*combined.bin`),
logging each step and the member's sha256. A malformed `artifact`, a repo not on
the controller's allowlist, or `artifact` together with `url` is a 422 at submit.

Token scope: `HIL_FIRMWARE_FETCH_TOKEN` is only used for repos matching
`HIL_FIRMWARE_FETCH_REPOS` (comma-separated `owner/name` globs, any case; default
`Gundry-Consultancy/*,adafruit/Adafruit_Wippersnapper_Arduino,adafruit/Adafruit_Wippersnapper_Python`),
and is only ever sent over https to `api.github.com/repos/<owner>/<name>/…` or
`raw.githubusercontent.com/<owner>/<name>/…` for such a repo. A `firmware.url` on any
other host (or for another repo) is downloaded without it. Use a fine-grained token
limited to those repos (`actions:read`, `contents:read`). Downloads are capped at
512 MiB and the extracted member at 64 MiB. MCP agents with images over 2 MiB use `upload_firmware_chunk` (or
`upload_firmware_file` on a stdio `hil-mcp`), see `docs/mcp.md`.

### `POST /v1/jobs` — submit a job

```jsonc
{
  "target": { "device": { "id": "mcu-feather-eink-29-rbw" }, "pool": "public" },
  "script": "firmware-bench",
  "params": {
    "firmware": { "path": "/…/uploads/…combined.bin", "offset": "0x0" },
    "window_minutes": 10,             // interactive hold after the pipeline
    "stages": [ /* see the stage vocabulary below */ ]
    // msc_filter optional — derived from the device serial when omitted
  },
  "secrets": { "IO_USERNAME": "hil", "IO_KEY": "hil",
               "WIFI_SSID": "…", "WIFI_PASSWORD": "…" },
  "timeouts": { "total_s": 1200 }
}
```

`target.device.id` selects a specific device (authoritative); omit it to match
by `pool`/`kind`/`model`/`capabilities`. Returns `202` + `{ id }`.

Device selection enriches the matched device with the DB's authoritative
hardware fields (`serial_port`, `hub_host_id`, `hub_port_path`,
`solenoid_channel`, `flasher`, `build_target`) — topology.yaml is only a seed.

For a DUT on an esp-usbip-bridge (`hub_host_id` is the bridge), `host_id`
names its USB/IP receiver: an SSH host (e.g. `rpi-hil006`) attaches the busid
and runs flash/serial there; `localhost` (or the bridge itself) attaches on the
controller. Move one with `PATCH /v1/devices/{id}` `{"host_id": "rpi-hil006"}`.

### `GET /v1/jobs?state=&device=&host=&limit=` — list jobs

Recent jobs, newest first, as `{ "jobs": [ <snapshot>, … ] }` (the snapshot
shape below). `state` filters by state: repeat it or comma-separate values;
`state=active` is every non-terminal state (`queued | assigned | preparing |
flashing | running`). `device` / `host` filter on the assigned device / host;
`limit` is 1–500 (default 50). Use it before submitting to see what already
holds the bench: today every firmware-bench protoMQ listens on the same fixed
ports (protoMQ `main` has no port settings yet), so two jobs that both launch
one on the same host collide (issue #21).

### `GET /v1/leases?active_only=true` — exclusivity leases

`[{ id, device_id, hub_host_id, job_id, kind, acquired_at, expires_at,
released_at }]`. `kind` is `exclusive_device` (a job or learn run holds one
DUT) or `exclusive_hub` (learn-usb holds a whole hub host). `active_only=false`
includes released leases. `POST /v1/leases` / `DELETE /v1/leases/{id}` take
and release one by hand (operator use).

### `GET /v1/jobs/{id}` — snapshot

`{ id, state, result, summary, … }`. `summary` (set when the job ends) holds
every `*_VERDICT` line the job's stages logged on the controller's own `bench` stream (DUT serial,
broker and script output are ignored), parsed, last line per verdict:
`{"CHECKIN_VERDICT": {"ok": "true", "uid": "…"}, "PROTO_SEND_VERDICT": {…}}`
(values are strings, as logged). `null` when no stage logged a verdict. `state` ∈ `queued | assigned | preparing |
flashing | running | finished | failed | cancelled | error | timeout`.
(`firmware-bench` runs its whole stage pipeline inside the **`flashing`** phase,
then holds in **`running`** until the window/lease expires.)

### `GET /v1/jobs/{id}/wait?since=<seq>&timeout=<s>` — long-poll events

Returns events with `seq > since`, blocking up to `timeout` s for new ones:

```json
{ "events": [ { "seq": 12, "kind": "log",   "payload": { "stream": "bench", "msg": "…" } },
              { "seq": 13, "kind": "state", "payload": { "state": "running" } } ],
  "next_since": 13, "state": "running" }
```

Poll loop: pass `next_since` back as `since`; stop when `state` is terminal
(`finished | failed | cancelled | error | timeout`). `kind` is `log` or `state`;
log `payload.stream` is `bench` (stage narration), `serial` (DUT serial), or
`protomq` (broker stdout). **Don't burn your poll budget** on the `serial`
stream flood — filter it out, or rely on the captured assets after the run.

### `POST /v1/jobs/{id}/cancel` · `POST /v1/jobs/{id}/extend`

Cancel the running job (cancels the asyncio task, not just a DB flag). `extend`
bumps an interactive hold's lease `expires_at` (body `{ "minutes": N }`).

### `GET /v1/jobs/{id}/assets` · `…/assets/{asset_id}/download`

Lists/streams the run's captured artifacts: `serial.log`, `flash.log`,
`protomq.log` (each line/command **UTC-ms timestamped** so they correlate), plus
the linked `firmware`. CI pulls these as proof instead of scraping the UI.
ESP flash jobs also save `identity.json` (the [board identity
check](#board-identity-check-esp-devices)) and, when secrets went into a LittleFS
image, `littlefs-secrets.json` (partition + `secrets.json` with credential values
masked to their last 4 characters).

### `GET /v1/devices/{id}` · `PATCH /v1/devices/{id}`

`GET` returns one device's detail (wiring, status, host, auxes).
`PATCH` is a partial update: only the fields in the body change, and the
response is the updated detail. Edits live in the DB; a restart reseeds from
`topology.yaml` unless you `POST /v1/topology/save` (see `GET
/v1/topology/drift`).

| Field | Type | Meaning |
|---|---|---|
| `power_control` | string \| null | Power backend: `null` (solenoid channel, else esptool reset), `bridge-port`, `bridge-port:force`, or `um-hub`. Leaving `um-hub` drops `power_hub`. |
| `power_hub` | object \| null | `power_control: um-hub` only: `{"url": "http://192.168.1.108", "port": 1..6}`, the Smart USB Hub's API port (= USB port - 1). Port 0 / USB port 1 is the hub's own ESP32-S3 and is rejected (422), and so is a `port` that does not match `hub_port_path` (which must end `.<port+1>`). Validated on the merged row, so a PATCH of `hub_port_path` alone is checked too. |
| `usb` | object \| null | Primary USB id `{"vid": "303a", "pid": "1001"}` (hex, stored lower-case). Extra ids: `POST /v1/devices/{id}/usb-ids`. |
| `usb_serial`, `hub_host_id`, `hub_port_path`, `solenoid_channel`, `bootsel_channel` | | USB wiring; `GET` returns all of them, plus `unavailable_kind` / `unavailable_reason`. |
| `mac` | string | Factory MAC of the board on this port (`aa:bb:cc:dd:ee:ff`; `-`, `.` or no separators accepted and normalised; an 8-byte EUI-64 with `ff:fe` folds to its 6-byte base). ESP jobs check it before writing: see [Board identity check](#board-identity-check-esp-devices). `null` clears it. |
| `chip` | string | esptool chip family (`esp32`, `esp32s2`, `esp32s3`, `esp32c6`, ...; `ESP32-S3` accepted). Checked with the MAC. |
| `ws_board_id` | string | WipperSnapper `Board ID` from the board's `wipper_boot_out.txt` (`metroesp32s2`; not the PIO `build_target`). `verify_checkin` then accepts only that board's check-in, and a boot_out naming another board fails the job. `null` clears it. |
| `force_power_probe` | bool | `true`: the availability reconciler skips its presence-first pre-check for this device and always runs the active power probe (solenoid on, check, off; or the bridge-port equivalent). It does not lift the shared-channel guard (that is `allow_shared_channel_probe`). `false` or `null` clears it. `GET` always returns it (`false` when unset). Use it only for a device whose presence check can lie (a hub that enumerates while the DUT behind it is dead). See [`device-availability.md`](device-availability.md). |
| `allow_shared_channel_probe` | bool | `true`: the availability reconciler's power probe may switch this device's solenoid channel even when other device records share it (they are power-cycled too). Without it a shared channel is never switched and the device is checked passively. Independent of `force_power_probe` (which only skips the presence-first check); set both to get the old combined behaviour. `false` or `null` clears it. `GET` always returns it. |
| `require_power_drop` | bool \| null | Default `true`: a power-OFF that leaves this device enumerated fails as `power_control_ineffective` (infra). `false`: the miss is only logged/noted, on every path (manual, `/v1/devices/{id}/power`, MCP, job stages, job teardown, reconciler probe, post-reboot bring-up); use it for a board powered from elsewhere (barrel jack, VIN, a back-powering log UART). A stage's own `require_power_drop` still wins. `null` resets to the default. Topology key of the same name (seed / export / drift). |
| `power_control_effective` | bool \| null | **Learned, not configured** (`hil_controller/power_learning.py`): did this device's last presence-checked power-OFF drop it? Written by job stages (a verified drop only while the job broker is up), job teardown, the reconciler probe and manual power; shown with `power_control_checked_at` / `power_control_reason` in `GET /v1/devices[/{id}]` and `GET /v1/targets`. `false` makes `s2_secrets_first: auto` engage, softens a `power_cycle` right after a booting esptool flash/verify to a logged miss, and at job teardown: the OFF is skipped (event `power_off_skipped`; `params.teardown_power_off: force`, or an observation older than 7 days, re-tests it) and an ineffective teardown OFF is not flagged unavailable again (only the first one is). `null` clears it after fixing the switch; `true`/`false` records an operator observation. Never seeded from or exported to the topology. Does not change `require_power_drop`. |

`GET` also returns `mac`, `chip`, `ws_board_id` and `build_target`. `mac`, `chip` and `ws_board_id` round-trip through `topology.yaml`
(seed, export, drift, save); like `usb_serial`, a value set in the DB survives a
restart even when the YAML leaves it blank. Jobs see every device column live
from the DB (a `PATCH` applies to the next job, no restart); a `null` `mac`,
`chip` or `ws_board_id` clears a value the topology file still has for jobs
at once (a restart seeds it again from the file unless the topology is saved). Extra USB ids (bootloader/app
VID:PID pairs) are added with `POST /v1/devices/{id}/usb-ids`, not `PATCH`.

### `POST /v1/devices/{id}/identify` — what board is on this port?

Read-only survey: reads the chip type and factory MAC of the board on the
device's port, on the host that owns it (`hub_host_id`, else `host_id`, as
firmware-bench), and compares them with the record. Nothing is written. Body
(optional): `{"esptool": "auto" | "always" | "never", "sudo": false}` (`sudo`
as a job's `params.sudo`; esptool always runs at 115200). MCP:
`identify_device`.

| What the host's sysfs shows at `hub_port_path` | How it is read |
|---|---|
| Espressif USB-Serial/JTAG `303a:1001` (S3 / C3 / C5 / C6 / H2) | its USB iSerial **is** the MAC: no esptool, no reset (`esptool: always` adds an esptool read for the chip, which **resets the running app**) |
| Espressif ROM over USB-OTG `303a:0002` (S2/S3 already in download mode) | **422**: the OTG ROM drops off USB when any esptool session ends, a `--no-stub --after no_reset` read included (job 4d1ffabb, 2026-12-09), and then needs BOOT+RESET by hand |
| UART bridge (CP210x / CH34x / FTDI) | `esptool read_mac` with its default reset: **the running app restarts**, nothing is written |
| nothing, unreadable, or no `hub_port_path` on record | **422** (USB mode unknown: it could be a native-USB board that esptool's reset would reboot) |
| a native-USB TinyUSB app (Adafruit S2/S3 VIDs) or TinyUF2 | **422**: esptool would need a 1200-baud touch. A firmware-bench job's identity check reads these |

The call holds an exclusive device lease (**409** while a job has the device),
**422** for hosts with no shell (esp-usbip-bridge), **502** when esptool cannot
connect, **422** for a recorded `mac` that is not a MAC address. Response:

```json
{"device_id": "mcu-feather-oled-fw-128x64", "port": "/dev/serial/by-path/...-port0",
 "verdict": "unrecorded", "observed": {"mac": "cc:db:a7:0c:73:a0", "chip": "esp32"},
 "recorded": {"mac": null, "chip": null},
 "detail": "board at ... is esp32 with MAC cc:db:a7:0c:73:a0; the device record has no MAC yet",
 "record_with": {"method": "PATCH", "path": "/v1/devices/mcu-feather-oled-fw-128x64",
                 "json": {"mac": "cc:db:a7:0c:73:a0", "chip": "esp32"}},
 "method": "esptool read_mac (--before default_reset --after hard_reset, resets the running app)",
 "usb": {"vid": "10c4", "pid": "ea60", "serial": "022AF71E"}}
```

`verdict` is `match`, `mismatch` (`detail`: `wrong board at <port>: expected
<mac>, saw <mac>`), `unrecorded` or `unreadable`.

### `GET|POST /v1/devices/{id}/power` · `GET /v1/hosts/{id}/power-hubs` — manual power

One device's own port per call, whatever powers it (`um-hub`, `bridge-port`,
or its solenoid channel). There is no bulk switch.

- `GET /v1/devices/{id}/power` reads, never switches: `{kind, label,
  readable, powered, port, hub}`. For `um-hub`, `port` is the hub's read-back
  (`enabled`, `occupied`, `fault`, `volts`, `ma`, start-up `power_mode`) and
  `hub` is `{fw, uptime_s, reset_reason, s3_usb_connected}`. A solenoid
  channel has no read-back (`readable: false`).
- `POST /v1/devices/{id}/power` `{"action": "on" | "off" | "cycle", "off_s":
  2.0, "force": false}` switches and returns the read-back, plus
  `verification`: how the OFF was checked (`Verified: ...` when the device
  left the bus and stayed gone 4 s, `OFF not verified (...)` when it was not
  enumerated before or has no `serial_port`). An OFF that did not drop the
  device is a `502` with `power-off had no effect on ...`
  (`power_control_ineffective`; for `um-hub`, whose read-back proved VBUS off,
  `um-hub port reported off but <device> still enumerated: back-powered or
  wrong port mapping`, `power_backfeed_suspected`), after power is switched
  back on; a device with `require_power_drop: false` gets it as a warning in
  `verification` instead. The token must
  allow the device's pool and carry `trusted-firmware` (as a firmware-bench
  job does), else `403`; `force` also needs `admin` (or the static token).
  `409` when a running job holds the device (send `force: true` to override),
  the device has no power control, or its solenoid channel feeds a whole hub
  (host `hub_feed_channels`: never switched); `422` for an invalid hub config;
  `502` when the backend failed (for `um-hub`: HTTP error, timeout, a
  read-back that disagrees, or an ON with the hub's `main5v` / `upstream5v`
  absent; no state change is claimed). `powered` in the read-back needs the
  port enabled **and** both hub rails present. Every call is audited
  (`power.manual`, plus `power.um_hub.switch` per hub switch).
- `GET /v1/hosts/{id}/power-hubs` is read-only: every Smart USB Hub the host's
  `um-hub` devices use, with each port's state, owning device and
  `power_mode`. The controller never writes `power_mode`.

MCP tools: `device_power_status`, `device_power`, `host_power_hubs`. Web UI:
the device's On / Off / Cycle buttons use the same path; the device form has
*Power control* `um-hub` plus *Smart USB Hub URL* / *port* fields.

Smart USB Hub API used (fw 2.3.0, [`docs/rest_api.md`](https://github.com/UnexpectedMaker/um_smart_usb_hub_6/blob/ad38d1a/docs/rest_api.md)):
`GET /api/hub`, `GET /api/ports`, `GET /api/ports/{n}`, `POST /api/port?n=&on=`.
Nothing else is reachable from the controller's client.

---

## `firmware-bench` stage vocabulary

`params.stages` is an ordered list of `{ "type": …, …opts }`. Handlers
(`adapters/bench_stages.py: STAGE_HANDLERS`):

| stage | what it does | common opts |
|---|---|---|
| `enter_bootloader` | get the chip into ROM download mode (1200-touch → USB-JTAG reset → hub recovery). **Skipped on a UART-bridge board** (CP210x / CH34x / FTDI by `usb.vid` or sysfs): esptool's own `--before default_reset` enters the ROM, and those boards' esptool steps get `before: default_reset` instead of `no_reset` (`entry: touch` / a step's `keep_before: true` opt out) | `attempts`, `reset_attempts`, `entry` |
| `erase` | `esptool erase_flash` | `before`/`after` (default `no_reset`) |
| `flash` | `esptool write_flash <offset>`. `littlefs_secrets: true` adds the job's `secrets.json`, as a LittleFS image of the board's filesystem partition, as a second segment of the same `write_flash` (`write_flash 0x0 fw.bin <fs_offset> littlefs.bin`: one esptool session, only the partition image uploaded, nothing padded; a later `verify` checks the firmware). A firmware that reaches into the partition is refused. Boards with no USB drive; see `write_secrets_littlefs` and [`secrets_storage`](#secrets-on-boards-with-no-usb-drive-paramssecrets_storage) | `offset`, `path`, `before`/`after`, `littlefs_secrets`, `secrets_extra`, `fs_offset`/`fs_size` |
| `verify` | `esptool verify_flash`. **Refused** after an esptool write whose `after` boots the app (omitted / `hard_reset` / `watchdog_reset` / `soft_reset`): the app writes its own flash first, so a good write reads back as a digest mismatch (write_flash already hash-verifies) | `offset`, `path`, `allow_after_reset` |
| `launch_protomq` | stand up a per-job broker on the controller (auto-inserted before the first `flash` when secrets are written). Also starts a **check-in recorder** on it (`+/ws-d2b/#`, `+/wprsnpr/#`, receive times kept), so `verify_checkin` accepts a check-in that landed after the DUT's last reset but before its own watcher subscribed | `record_checkins` (true) |
| `start_serial_log` | attach serial capture (auto-inserted before the first `power_cycle`) | — |
| `power_cycle` | solenoid (or esp-usbip-bridge hub port, `power_control: bridge-port`, or Smart USB Hub port, `um-hub`) cold-boot; **awaits the DUT's USB node disappearing then re-enumerating** (detection, not fixed timers). The DUT must be continuously gone for `absent_confirm_s` (starting within `disappear_timeout_s`) and still gone right before the ON; otherwise the stage fails as infra (`power-off had no effect on ...`, `power_control_ineffective`; um-hub: `power_backfeed_suspected`) after power is restored ON | `off_s` (solenoid: the long OFF press hold; unset = host `solenoid_timing.off_hold_s`, 3.0 s, which is also the minimum: a shorter `off_s` is raised to it), `settle_s`, `await_enumeration`, `disappear_timeout_s` (10), `absent_confirm_s` (4), `reappear_timeout_s`, `require_power_drop` (default: the device's field, else true; false = only log an ineffective OFF) |
| `write_secrets_msc` | drop `secrets.json` on the DUT's MSC volume (needs the app booted → run a `power_cycle` first). On a board with no USB drive, `params.secrets_storage: auto` (default) turns it into the LittleFS form, see [below](#secrets-on-boards-with-no-usb-drive-paramssecrets_storage). `secrets_extra` deep-merges other WipperSnapper keys (e.g. `{"network_type_wifi": {"network_country": "GB"}}`); credential/broker fields from `secrets` always win and extra values are never logged | `msc_filter` (else derived), `secrets_extra` |
| `write_secrets_littlefs` | `secrets.json` for a board with **no USB drive** (WipperSnapper on Huzzah32, Feather ESP32 V2, QT Py ESP32 Pico, ESP32-C3 / C5 / C6): builds a LittleFS image holding `/secrets.json` (same JSON as `write_secrets_msc`) for the board's filesystem partition and writes it with its own `esptool write_flash`, releasing the serial capture for its esptool sessions. Place it after `flash`, before `power_cycle`, with `before`/`after: no_reset` in a no-reset chain, or after a `power_cycle` with esptool's default reset. Partition: stage `fs_offset`/`fs_size`, else the partition table inside the job's firmware (0x8000 of a merged image), else the WS boards definition (`0x3D0000`/128 KiB on 4 MB boards, `0x670000`/1.5 MiB on 8 MB ESP32 boards). A native-USB ESP32-S2 is refused (download mode does not survive a second session): use `littlefs_secrets: true` on its `flash` | `before`/`after`, `secrets_extra`, `fs_offset`/`fs_size`, `io_url`/`io_port` |
| `print_boot_log` | dump `wipper_boot_out.txt` from the MSC (auto-inserted after the last `power_cycle`). Skipped on a board with no USB drive (the LittleFS boards of `secrets_storage`) | `force` |
| `verify_checkin` | wait for the DUT to check in to the broker; logs `CHECKIN_VERDICT ok=true\|false` (lightweight smoke test, no injection). Listens only under the job's IO user (`<user>/ws-d2b/#`, `<user>/wprsnpr/#`, plus protoMQ `state/clients` for a device that connected first) and accepts only the DUT's uid: WipperSnapper uids are `<board id><MAC digits>` (v1 `io-wipper-…`), matched against the board id / MAC from the DUT's own `wipper_boot_out.txt` (`print_boot_log`; read here once if not yet known) or the device record's `ws_board_id` / `mac_address`. Other boards are logged as `ignoring <uid>` and never pass; `ok=false` lines list them as `ignored=`. If the boot_out and the record both give a board id or MAC and they differ, the stage fails (`boot_out identity … doesn't match record … (check msc_filter …)`). After a stage that resets the DUT while the broker is up (flash, erase, verify, power_cycle, bootloader / rescue stages), only a check-in published while the watcher listens counts: `state/clients` (which has no connect time and can list the DUT's pre-reset session) and retained messages are ignored. The same filter applies to inject stages that wait for their own check-in | `checkin_timeout_s`, `proto` (`v1`/`v2`/`auto`), `soft`, `io_username`, `expect_board_id`, `expect_mac`, `expect_uid`, `match_identity` (`false`: user filter only), `fresh_checkin` (`true`/`false`: force or skip the fresh-check-in rule) |
| `inject_pixelwrite` | the #926/#927 regression: fire a v1 pixelWrite, detect crash-vs-graceful; logs `PIXELWRITE_VERDICT rebooted=true\|false` | `pin`, `color`, `checkin_timeout_s`, `observe_s` |
| `inject_protobuf` | send one protobuf to the checked-in DUT through the job's protoMQ (`POST /api/echo`): `message_type` + `payload_json` (any v2 `ws.*` or v1 `wippersnapper.*` broker->device message, validated against the broker's imported protos and wrapped in its envelope / v1 subtopic), a whole `BrokerToDevice` as `payload_json` or `payload_hex`, or a builder `kind`: `display_add` / `display_write` / `display_modify` / `display_remove` (SPI TFT/EPD, I2C OLED/char LCD/LED backpack; `params.proto` `alpha.6` default, `alpha.5`, `v1`) or `display_add_i8080` (`alpha.1`/`alpha.2`/`alpha.5` default; `alpha.6` refused, #247 has no i8080). `echo` captures + decodes the broker's delivery and the device replies (`PROTO_ECHO`, `PROTO_SEND_VERDICT`, `proto-echo.jsonl` asset). Logs `INJECT_VERDICT published=true`. See [Sending protobufs](#sending-protobufs-generic-sender-display-builders-echo) | `message_type`, `payload_json`, `payload_hex`, `kind`, `params`, `echo`, `protobuf_ref`, `uid`, `topic`, `settle_s` |
| `inject_i2c_probe` | fire a v2 I2C `Probe` (bare bus or one mux channel) at a checked-in DUT and capture the reply; logs `I2C_PROBE_VERDICT scan=… found=[0x..]` per scan | `pin_scl`, `pin_sda`, `addresses`, `mux_address`, `mux_channel` |
| `inject_i2c_scan_v1` | v1-style full I2C scan; logs `I2C_SCAN_VERDICT port=<n> found=[0x..]` per port | `port` |
| `inject_i2c_settings` | inject a component add + settings and read back its events; logs `I2C_SETTINGS_VERDICT label=… status=ok\|error\|no_event readings={…}` | `settings`, `label` |
| `select_i2c_strand` / `isolate_i2c_strand` | route a shared I2C component strand to **this** DUT via the ADG729 analog strand-mux (break-before-make; auto-prepended when `target.requires` names components), or isolate it; logs `I2C_STRAND_MUX_VERDICT` | `strand`, `group`, `channel` |
| `capture_display` | photograph the DUT panel via the camera server (+ ROI crop), registered as a job asset; logs `DISPLAY_CAPTURE_VERDICT` | `camera_url`, `roi`, exposure/focus opts |
| `bootloader_touch` | 1200-baud touch to flip a running app into ROM download (lighter than `enter_bootloader`) | — |
| `diagnose` | classify a stuck boot state | — |
| `io_api_component` | **staging / dev-lan only.** Create / update / delete a WipperSnapper v2 component feed through the real IO REST API (`POST\|PUT\|DELETE /api/v2/{IO_USERNAME}/groups/{device_key}/feeds[/{feed_key}]`, `X-AIO-Key` from job secrets); logs `IO_API_VERDICT status=<http> key=<feed key> action=<a> ok=…` | `action` (create/update/delete/batch), `feed`, `batch`, `device_key`, `feed_key`, `expect_status`, `soft`, `label` |
| `io_ws_publish` | **staging / dev-lan only.** Publish a JSON frame (`i2cScanAll` / `i2cProbe`) to `{IO_USERNAME}/ws-w2b/{device_key}` over IO MQTT (TLS on 8883); logs `IO_WS_PUBLISH published=true` | `payload`, `device_key`, `qos`, `label` |
| `io_ws_expect` | **staging / dev-lan only.** Subscribe to `ws-b2w` / `ws-r2b`, run the guarded `step`, wait for a matching JSON frame; logs `IO_WS_VERDICT matched=true\|false action=<a> topic=<t> elapsed_s=<s>`. A matched `checkin` captures the device key | `action`, `step`, `match`, `match_contains`, `topics`, `timeout_s` (5), `soft`, `label` |
| `serial_probe` | **rescue.** Poke the console (enter / ctrl_c / ctrl_d / `{"hex": …}`), capture, classify the response (`circuitpython_repl` / `circuitpython_safe_mode` / `micropython_repl` / `boot_banner_detected` / `silent` / `other`); logs `SERIAL_PROBE_VERDICT classification=… bytes=…` + a `serial-probe.log` asset. Non-destructive | `pokes`, `settle_s` (1), `capture_s` (5), `expect` (regexes — StageError when none match), `serial_baud`, `rts` |
| `enter_bootsel` | **rescue.** Cold-boot an RP2040/RP2350 into BOOTSEL: hold the bank-B press solenoid (`bootsel_channel`, honouring `bootsel_inverted`), power-cycle the bank-A channel (the OFF verified as in `power_cycle`: an OFF that leaves the DUT up fails as `power_control_ineffective`, BOOTSEL still released), release. StageError when the device has no `bootsel_channel` | `bootsel_channel`, `solenoid_channel`, `bootsel_inverted`, `off_s` (unset = host `solenoid_timing.off_hold_s`, 3.0 s, also the minimum), `settle_s` (1.5), `require_power_drop`, `disappear_timeout_s` (10), `absent_confirm_s` (4) |
| `picotool_rescue` | **rescue.** Run `picotool` on the DUT host: `info` (-a, parsed into `PICOTOOL_VERDICT`), `reboot_bootsel` (`reboot -f -u`), `load` (`load -v -x` of the staged firmware), `erase` (picotool >= 2.0), `reboot`. `load`/`info` retry once via `enter_bootsel` when no BOOTSEL device answers | `action`, `bootsel_fallback` (true), `bootsel_settle_s` (3) |
| `esptool_rescue` | **rescue.** Enter the ROM download loader (full `enter_bootloader` ladder), then `chip_id` / `flash_id` (cheap aliveness/identity probe) / `read_mac` / `erase_flash` / `write` (staged firmware at `address`, default 0x0, with the flash stage's retry + hub recovery); logs `ESPTOOL_RESCUE_VERDICT` | `action`, `address`, `enter_download` (true), `before` (default_reset \| usb_reset \| no_reset \| no_reset_no_sync), `after` (hard_reset \| soft_reset \| no_reset \| no_reset_stub \| watchdog_reset) — omitted opts emit no flag (esptool defaults) |
| `bossac_rescue` | **rescue.** Run `bossac` against a SAM (SAMD21/SAMD51) DUT: `info` (`bossac -i`, device parsed into `BOSSAC_VERDICT`), `erase` (`-e` above the app offset — the bootloader region is never touched), `write` (staged firmware via the combined `-e -w -v [-b -R] --offset=<app>` call; `reset: false` stays in SAM-BA for chained ops). Bootloader entry reuses the SAM 1200-baud-touch ladder | `action`, `bootloader_entry` (auto \| skip), `reset` (true), `require_port` |

`launch_protomq` / `start_serial_log` / `print_boot_log` are inserted
automatically at the right moments unless you place them explicitly
(`launch_protomq` also for `write_secrets_littlefs` and `flash` with
`littlefs_secrets`).

### Board identity check (ESP devices)

`params.verify_identity` picks the mode (also honoured by arduino-ws
host-local flashes):

| Value | What happens |
|---|---|
| `auto` (default) | `enforce` when the device record has a `mac`, else `off` |
| `enforce` | read, and stop the job on a mismatch (or on no readable MAC when one is recorded) |
| `observe` | read, log the `BOARD_IDENTITY` line and write `identity.json`, never stop the job (a mismatch is a `WARNING` line) |
| `off` | no read, no extra esptool session |

`true` / `false` mean `enforce` / `off`; any other value fails the job before
it starts. So a device with no recorded MAC gets no extra esptool session
unless the job asks for `observe` (the way to learn a MAC from a job).

When it reads, it does so before the first stage that erases or writes an ESP
chip over esptool (`erase`, `flash`, `esptool_rescue` `erase_flash`/`write`,
`write_secrets_littlefs`), once, on the DUT's own host: `esptool --baud 115200
--before <that stage's before> --after no_reset --no-stub read_mac`. The ROM
answers without a stub, so a USB-Serial/JTAG or UART-bridge chip stays in
download mode. A UART-bridge board (CP210x / CH34x / FTDI, by the record's
`usb.vid` or the host's sysfs) is read with `--before default_reset` whatever
the stage says: an earlier probe can leave its ROM at 921600, where a 115200
`no_reset` read gets no answer. The read is always at 115200, whatever
`esptool_baud` says: above 115200 esptool switches the ROM's baud, and with
`--no-stub --after no_reset` nothing resets it, so the next `--before
no_reset` session (the erase) would not reach a UART-bridge chip. The job's
own sessions keep `esptool_baud`. Then:

**A board in the USB-OTG ROM gets no read of its own** (every native-USB
ESP32-S2, and an S3 whose touch landed on `303a:0002`): that ROM drops off USB
when an esptool session ends, even the `--no-stub --after no_reset` read above
(job 4d1ffabb: the Metro S2 never re-enumerated and the flash found no port).
Instead:

1. **Before writing**, the MAC the running WipperSnapper app wrote to
   `wipper_boot_out.txt` is compared with the record: read earlier in the job
   (`print_boot_log`, `verify_checkin`) or, for an S2, straight from its drive
   (found by the job's `msc_filter`) just before the 1200-baud touch (read-only, no
   reset; `read_boot_out: false` on `enter_bootloader` skips it). A mismatch
   stops the job with nothing written. `identity.json` `method`:
   `wipper_boot_out.txt MAC Address`.
2. **Otherwise from the write session itself:** esptool prints the chip and
   `MAC:` when it connects, and the check runs on that output when the
   session ends. esptool cannot be stopped between connecting and writing, so
   a wrong board has been written by then; the job stops right there, before
   any secrets write or check-in, with `... This flash session already wrote
   it ...`, and no retry, recovery or power cycle follows. A failed session
   whose output already shows a wrong board stops the same way.

`BOARD_IDENTITY ... source=wipper_boot_out.txt` / `source=session-connect` say
which one ran.

- **Record's `mac` (or `chip`) differs:** the job stops with `wrong board at
  <port>: expected <mac>, saw <mac>` before anything is erased or written, with
  no retry, recovery or power cycle. The job ends in state `error` (an infra
  error, not a test verdict). Fix the cabling or the record.
- **Record has no `mac`** (`enforce` / `observe` only): the job logs what it
  saw and continues. The `identity.json` asset carries the `PATCH
  /v1/devices/{id}` body that records it.
- **esptool printed no MAC:** `enforce` fails closed when the record has a
  `mac` (`could not read the board identity ...`), else warns and continues.
- **The record's `mac` is not a MAC address:** `enforce` stops with `the
  recorded mac ... is not a MAC address` (infra error); `observe` warns.

The log line is `BOARD_IDENTITY verdict=match|mismatch|unrecorded|unreadable
mac=<mac> chip=<chip> port=<port> mode=<mode>`. A matching or unrecorded read
also gives `verify_checkin` the DUT's MAC before any boot_out read. Flashers
other than esptool (`uf2-msc`, `bossac`, `picotool`, `pio`) and
`bridge_rescue` are not checked.

### Matrix 2026-12-09 safeguards (job params)

| Param | Default | What it does |
|---|---|---|
| `assert_no_reset_after_checkin` | `true` | After a passing `verify_checkin`, the serial capture is scanned at the end of the run for reboot markers (`ESP-ROM:`, `rst:0x..`, `[ws:boot] build=`, `task_wdt`, `Guru Meditation`). One found fails the job (`RESET_AFTER_CHECKIN_VERDICT ok=false`). A stage that resets on purpose (power_cycle, flash, rescue stages, `inject_pixelwrite`, `diagnose`, any stage with `expect_reset: true`) disarms it until the next check-in; `verify_checkin` `no_reset_after: false` skips arming |
| `chip_flash_size` | from the record | The chip's flash (`4MB`). Else an `N<MB>` module code in the record's build target / model / id (`qtpy_esp32s3_n4r2` = 4 MB); an esptool `flash_id` the job runs anyway (the `enter_bootloader` download-mode probe prints `Detected flash size`) overrides both. Unknown: logged, not checked. A `flash` whose image header asks for more is refused before writing (an 8 MB-header app on a 4 MB QT Py boot-looped it off USB) |
| `patch_flash_size` | `false` | Instead of refusing, let esptool rewrite the header to the chip's size (`write_flash --flash-size <size>`). Only where esptool really does: an image written at the chip's bootloader offset with the header first (an S3/C3/C6 combined image at 0x0). An app at 0x10000 or an ESP32/S2 merged image is still refused. A `flash` stage's own `flash_size` is passed through as is |
| `s2_secrets_first` | `auto` | Native-USB ESP32-S2 with no power switch that works (record: no `solenoid_channel` / `power_control`, `require_power_drop: false`, or a learned `power_control_effective: false`) and WipperSnapper running on it now: `secrets.json` goes onto the old app's drive first (`launch_protomq` first), then ONE `write_flash` with no erase ending in `watchdog_reset` boots the new firmware with it; the power cycles around the old secrets write are dropped. `true` also applies it to a board whose record has a power switch; `false` turns it off. Either way it needs WipperSnapper on the board (`wipper_boot_out.txt` on its drive, looked for over ~30 s, `s2_secrets_first_probe_attempts`), and that file's MAC must match the record's (`verify_identity`) before the secrets are written |

Secrets stages (`write_secrets_msc`, `write_secrets_littlefs`, `flash` `littlefs_secrets`) of a job whose
secrets carry no `WIFI_SSID` get the bench Wi-Fi (`HIL_BENCH_WIFI_SSID` / `_PASSWORD`, as the web UI always did);
with neither, the job fails while its stages are built, before any hardware moves (`no Wi-Fi SSID for
secrets.json ...`), instead of writing a `secrets.json` the board halts on. `allow_no_wifi: true` on the stage skips the check. `flasher: uf2-msc` on a native-USB
ESP32-S2/S3 with a `.bin` image runs the native esptool path instead; with a `.uf2` it fails fast when the board
sits in its ROM (TinyUF2 is not reachable from there). `esptool_rescue` and `uf2-msc` stages pause the serial
capture while they run, and job teardown switches the DUT off before it stops protoMQ (WipperSnapper reboots
when its broker goes, which looked like a working OFF).

### Secrets on boards with no USB drive (`params.secrets_storage`)

WipperSnapper Arduino on a chip with no USB-OTG (classic ESP32 incl.
Huzzah32, Feather ESP32 V2 / PICO, ESP32-C3 / C5 / C6 / H2) has no USB drive:
it reads `/secrets.json` from LittleFS. `params.secrets_storage`:

| Value | What happens |
|---|---|
| `auto` (default) | the bench decides per board: the record's `chip` when set, else the WS LittleFS boards table (`build_target` / `model` / `id`), else the ESP32 part named in `esptool_chip` or `model` (`Feather ESP32-C6`, `Huzzah32 ESP32 Feather v1`). No-OTG families get LittleFS; S2 / S3 / P4, SAMD, RP2040 and non-esptool flashers keep the drive |
| `msc` | never convert: `write_secrets_msc` stays |
| `littlefs` | always convert |

Converting rewrites each `write_secrets_msc` before the run (so existing
callers such as the WS-Arduino CI chain need no edits): it becomes
`littlefs_secrets: true` on the last esptool `flash` of the job's own
firmware before it (the secrets stage and a `power_cycle` it leaves doubled
are dropped), or, with no such flash, a `write_secrets_littlefs` in its
place. `io_url` / `io_port` / `secrets_extra` go with it. The `bench` log
says which and why. The controller needs the `littlefs` extra (`pip install
-e '.[littlefs]'`); without it these jobs fail with that hint.

### Board rescue (`params.bare: true`)

The rescue stages (`serial_probe`, `enter_bootsel`, `picotool_rescue`,
`esptool_rescue`, `bossac_rescue`) recover a wedged / dead-firmware DUT through the normal job
queue. Set **`params.bare: true`** on the job so the `launch_protomq`
auto-insert is suppressed (rescue never needs the app broker; the
`start_serial_log` / `print_boot_log` inserts are kept), and usually
`window_minutes: 0`. Work non-destructively first: probe → BOOTSEL /
download-mode entry → erase/reflash. A ready-made probe list ships as
`RESCUE_PROBE_STAGES` in `bench_stages.py`:

```json
{"script": "firmware-bench",
 "target": {"device": {"id": "pico-hil003"}},
 "params": {"bare": true, "window_minutes": 0, "stages": [
   {"type": "start_serial_log"},
   {"type": "serial_probe", "pokes": ["enter", "ctrl_c", "enter"], "capture_s": 5}
 ]}}
```

The probe transcript lands as a `serial-probe.log` job asset; picotool/esptool
identity output is parsed into `PICOTOOL_VERDICT` / `ESPTOOL_RESCUE_VERDICT`
lines and the flash.log transcript. `picotool` must be installed on bench hosts
that own RP2040/RP2350 DUTs. All three port-touching rescue stages **fail
fast** when the DUT's serial port is unset or absent (one `test -e` on the
host, StageError `serial port <path> not present on host <host>`) instead of
letting esptool spin through connect retries; `require_port: false` skips the
existence check (e.g. an RP2040 already sitting in BOOTSEL exposes no CDC
node, and picotool reaches it over raw USB).

`esptool_rescue` reset semantics: `before`/`after` are emitted only when set —
absent means esptool's own defaults. The default `default_reset` entry
(DTR/RTS) is right for UART-bridge wiring (external USB-UART adapter driving
EN/IO0); use `usb_reset` for native-USB-connected chips; `no_reset` targets a
board already sitting in the bootloader, pairing with a prior stage's
`after: no_reset` for chained operations. `after: watchdog_reset` restarts the
app via the RTC watchdog where an RTS-style `hard_reset` is unavailable or
would drop a native-USB port. The web UI equivalent is `/ui/rescue/{device}`
(see `docs/web-ui.md`). Design note: `docs/notes/board-rescue.md`.

#### On-bridge rescue: `bridge_rescue` (esp-usbip-bridge DUTs)

A DUT whose hub host is an esp-usbip-bridge can be rescued **through the
bridge's own API** instead of being `usbip attach`ed and driven by host tools.
One stage type, `bridge_rescue`, with `action`:

| action | bridge endpoint | feature (>= 1) | params |
|---|---|---|---|
| `info` | `GET .../rescue` | `device_info` | — |
| `console` | `POST .../console` | `console` | `pokes`, `serial_baud` (115200), `settle_s` (1), `capture_s` (3, ≤10), `dtr`, `rts`, `max_bytes`, `port`, `expect` |
| `reset` | `POST .../reset` | `reset` + `mode` in `reset.modes` | `mode` (required), `port`, `wait_ms` |
| `esp_info` / `esp_flash` | `esp/info`, `flash/esp` (job) | `flash_esp` | `address` (0x0), `before`, `after`, `baud`, `stub`, `verify`, `erase_all` |
| `picoboot_info` / `picoboot_load` | `picoboot/info`, `flash/picoboot` | `flash_picoboot` | `address`, `reboot`, `erase_all`, `flash_size`, `verify` |
| `samba_info` / `samba_flash` | `samba/info`, `flash/samba` | `flash_samba` | `offset`, `erase`, `verify`, `reset` |
| `uf2_copy` | `flash/uf2` | `flash_uf2` | `path`, `method`, `enter_bootloader` |

Endpoints are under `/api/usb/devices/{busid}/`, busid = the device's
`hub_port_path`. Flash actions upload the job's firmware (`params.firmware.path`
or an upload) to `PUT /api/rescue/files/{name}` (checked against
`limits.rescue_staging_bytes`), poll `GET /api/rescue/jobs/{id}` and delete the
staged file afterwards. Before anything is sent the stage reads the bridge's
live `GET /api/capabilities` and refuses (StageError, nothing posted) when the
feature is missing — **a pre-1.0 bridge (404 there) never gets these, whatever
firmware commit it runs**. A job made *only* of `bridge_rescue` stages never
attaches the DUT over USB/IP and opens no local serial port (the bridge
refuses rescue with 409 while the device is imported). Output: the result JSON
in flash.log, `BRIDGE_RESCUE_VERDICT action=… ok=true`, and for `console` a
`SERIAL_PROBE_VERDICT … via=bridge` line plus the `serial-probe.log` asset.
Never changes hub port power.

```json
{"script": "firmware-bench",
 "target": {"device": {"id": "mcu-s31-d19c04-on-s31-d19bee"}},
 "params": {"bare": true, "window_minutes": 0, "stages": [
   {"type": "bridge_rescue", "action": "console", "pokes": ["enter"], "capture_s": 3}
 ]}}
```

UI: the **Through the bridge** panel on `/ui/rescue/{device}` and the
**Route: through the DUT's bridge** option on `/ui/tools` (esptool/picotool/
bossac actions mapped onto the bridge's; erase-only runs have no equivalent).

### Real IO stack stages (`broker: staging` / `dev-lan`)

`launch_protomq`, `verify_checkin` and every `inject_*` stage only work against
the per-job protoMQ, so an external-broker job used to be limited to flash,
secrets and `assert_serial`. The three `io_*` stages drive WipperSnapper v2
through the real IO stack (io-rails "WS V2"): Rails emits
`{action: addComponent|modifyComponent|removeComponent}` on
`{user}/ws-r2b/{device_key}` after a feed create/update/destroy; the browser
publishes `i2cScanAll` / `i2cProbe` on `{user}/ws-w2b/{device_key}` and listens
on `{user}/ws-b2w` for `{deviceId, action: checkin|i2cScanResults|error, args}`.

- **Gating.** The job profile (`/v1/job-profiles`, MCP `prepare_job`) allows
  them only for `broker: staging` or `dev-lan`, never production or protoMQ,
  including when nested as a `step`. It stamps `io_host` / `io_port` from the
  job's broker; a stage that sets its own host or credentials is rejected. The
  handler also refuses any `*.adafruit.com` host on raw `POST /v1/jobs`, and
  `io_api_base` may change only scheme/port, never the host. `io_api_base` /
  `tls` overrides are accepted only for `dev-lan`; staging always uses HTTPS
  and MQTT TLS (8883).
- **Credentials** are the job's `IO_USERNAME` / `IO_KEY` secrets (an AIO key,
  never a password); the key is masked to its last 4 characters in every log
  line, error and asset.
- **Subscribe before acting.** Wrap the action as the `step` of an
  `io_ws_expect`: it subscribes (and checks the SUBACK) first, then runs the
  step, then waits. A standalone `io_ws_expect` after the action can miss the
  reply. `timeout_s` counts from just before the step (publish → reply, like
  the IO UI's scan timer), so a `checkin` around a `power_cycle` needs a budget
  that covers the reboot (e.g. 120). The verdict carries `elapsed_s=`, the
  measured publish-to-reply gap. Retained frames are ignored. If one of the
  default `ws-b2w` / `ws-b2w/#` subscriptions is ACL-denied it is logged and
  skipped; only all-denied is infra.
- **Device key** comes from a stage `device_key`, or from an earlier
  `io_ws_expect action: checkin` (its `deviceId`, assumed to equal the IO group
  key; not yet verified against staging). The last `io_api_component` create's
  feed key is reused by later update / delete stages. On a shared account
  (several bench DUTs on one IO user), a key-less `checkin` expect captures the
  first device that checks in: pass `device_key`, or add a
  `match: {"args.machineName": ...}`.
- **Matching.** `action` must equal; `match` is `{dotted.path: value}` exact
  equality (`args.results.0.sda`); `match_contains` is list-contains /
  substring. When a device key is known, a frame must carry it as `deviceId`
  (or in the topic), because `ws-b2w` is shared by every device on the
  account; set `match_device: false` to opt out. Default topics:
  `ws-r2b/<key|#>` for the component actions, else `ws-b2w` + `ws-b2w/#`.
- **Batch (multi-component) route.** `io_api_component action: batch` posts
  `{"batch": {"create": [...], "update": [...], "destroy": [...]}}` to
  `/api/v2/{IO_USERNAME}/feeds/batch`, the IO wizard's I2C path; bare feed keys
  are prefixed with `{device_key}.`. Rails emits `addMultiComponent` (create
  only), `removeComponent` (destroy only) or `modifyMultiComponent`, and
  `io_ws_expect` listens on `ws-r2b` for those actions by default.
- **Labels.** An optional `label` (`[A-Za-z0-9][A-Za-z0-9_.-]*`) is echoed as
  `label=<l>` in that stage's `IO_API_VERDICT` / `IO_WS_PUBLISH` / `IO_WS_VERDICT` /
  `IO_INFRA_ERROR` line, so a suite can tie each verdict to its probe
  (see `examples/io-staging-ws-v2/`).
- **Infra vs verdict.** HTTP 401/403/429, network/TLS errors, MQTT CONNACK
  refusal, a SUBACK 0x80, or a message on `{user}/errors` / `{user}/throttle`
  log `IO_INFRA_ERROR stage=… kind=auth|acl|throttle|network` and fail the
  stage **without** a verdict line. Broker ACLs on `ws-w2b` / `ws-r2b` for user
  keys are not yet verified on staging, so expect `kind=acl` until they are.
  Any other HTTP status (e.g. a 500 from a rename-only PUT) is a verdict.

```json
{"stages": [
  {"type": "enter_bootloader"}, {"type": "erase"}, {"type": "flash"}, {"type": "power_cycle"},
  {"type": "write_secrets_msc"},
  {"type": "io_ws_expect", "action": "checkin", "timeout_s": 120,
   "step": {"type": "power_cycle"}},
  {"type": "io_ws_expect", "action": "i2cScanResults",
   "match_contains": {"args.results.0.found": [118]},
   "step": {"type": "io_ws_publish",
            "payload": {"action": "i2cProbe", "targets": [{"sda": 41, "scl": 40}],
                        "addresses": [118]}}},
  {"type": "io_ws_expect", "action": "addComponent",
   "step": {"type": "io_api_component", "action": "create",
            "feed": {"name": "bme280 pressure", "wipper_pin_info": {
              "isI2C": true, "type": "bme280:pressure", "period": 30,
              "i2cDescriptor": {"sda": 41, "scl": 40, "i2cAddress": 118}}}}},
  {"type": "io_ws_expect", "action": "removeComponent",
   "step": {"type": "io_api_component", "action": "delete"}}
]}
```

**v2 broker wire contract.** The injection stages talk to the DUT over the
per-job protoMQ broker on two per-device topics: `<io_user>/ws-b2d/<uid>`
(broker → device, a `ws.signal.BrokerToDevice`) and `<io_user>/ws-d2b/<uid>`
(device → broker, a `ws.signal.DeviceToBroker`). `<io_user>` is the username the
DUT actually uses: the user a `verify_checkin` saw it check in under, else the
`IO_USERNAME` written to its `secrets.json` for this job. With placeholder
creds on the local broker (`IO_KEY` empty or `placeholder`, `IO_USERNAME` empty,
`hil` or `placeholder`) that is a username derived from the job id, not `hil`. Stages pick it up themselves, so an explicit
`io_username` on an inject is only needed to target some other user on purpose.
Other bench boards whose old secrets point at the same broker host join every
job's broker, so when you supply a real `IO_USERNAME`, use a unique one per job;
`verify_checkin` also rejects any uid that isn't the DUT's (see its row above).
`inject_protobuf` publishes via
protoMQ's `POST /api/echo` (the payload is the encoded protobuf sent as a
**latin1** string). The message *shape* — oneof members and field numbers — is
defined by the current [`Wippersnapper_Protobuf`](https://github.com/adafruit/Wippersnapper_Protobuf)
`.proto` and the firmware's own nanopb headers; treat those as ground truth
(they move as the protos evolve). The encoders in `adapters/ws_*_inject.py`
follow the headers and are updated when the proto changes — so don't rely on a
field number written down in prose. protoMQ's own HTTP control API
(`/api/echo`, `/api/autoresponse`, `/api/scripts/*`) is documented in its README.

**Verdict detection** (`inject_pixelwrite`): a crash resets the chip within ~1–2s
(seen in the serial log immediately) but the device can't re-checkin over MQTT
until WiFi+broker reconnect (15–40s). The stage races a **serial reset-banner**
watcher against the **MQTT re-checkin** and takes whichever proves a reboot
first — so a real crash isn't misreported as "survived". The grep-able verdict
line is the contract; the stage itself never pass/fails on the reboot (the harness
compares the two builds).

---

## protoMQ and protobuf refs (`firmware-bench` params)

Each firmware-bench job that runs `launch_protomq` clones protoMQ into the job
directory, imports the WipperSnapper protos from a Wippersnapper_Protobuf ref
(`npm run import-protos`), builds it and starts a private broker. Job params
pick what gets cloned. When they are absent, controller settings apply (env
vars in `run/controller.env`):

| param | default (setting / env) | meaning |
|---|---|---|
| `protomq_repo` | `https://github.com/adafruit/protomq.git` (`HIL_PROTOMQ_REPO`) | broker repo |
| `protomq_ref` | `displays-v2-testing` (`HIL_FIRMWARE_BENCH_PROTOMQ_REF`) | broker branch, tag or full 40-char SHA |
| `protobuf_repo` | `https://github.com/adafruit/Wippersnapper_Protobuf.git` (`HIL_PROTOBUF_REPO`) | proto source for `import-protos` |
| `protobuf_ref` | `api-v2` (`HIL_PROTOBUF_REF`) | proto ref: branch, tag or **full 40-char SHA** (a short SHA is not fetched) |
| `protomq_script` | none | play script under protoMQ `scripts/` to activate once the broker is up (e.g. `reverse-tft-s3-demo.json`) |
| `protomq_pat` | none | token for a private protoMQ fork (never logged) |

The proof logs show what was built: `BUILD_SOURCE` and `PROTOBUF_IMPORT_VERDICT`.

**Pin `protobuf_ref` to the firmware's proto layout.** The broker encodes play
scripts and `payload_json` with the protos it imported, so they must match what
the flashed firmware decodes (its `src/protos/VERSION`). `api-v2` moves:
Protobuf#235 renamed the display interface arms (`spiTft`/`spiEpd` → `spi`),
#246 drops `Write.name`, and #247 turns `DisplayProperties` field 5 into
`hide_status_bar`. Scripts written for the alpha.1 layout (`interfaceType.spiTft`,
`write.name`, e.g. `reverse-tft-s3-demo.json`) need
`protobuf_ref: "5fd06d0c1307d021d51410bacfb224574e0511df"` (`5fd06d0c13`, the `api-v2` commit before the #235 merge) when
the DUT runs alpha.1 firmware such as UAT `ecdf1ab`. The controller's own
display builder takes the layout separately (`inject_protobuf kind=display_add_i8080`,
`params.proto`).

**`api-v2` is now alpha.6.** Protobuf#247 merged on 2026-12-09 as `7e536f8`,
so the `api-v2` default now resolves to `2.0.0-alpha.6` and **every job that
does not pin `protobuf_ref` builds the broker with #247 protos**
(`hide_status_bar`, no i8080/TTL/DSI descriptor arms). Firmware built on an
earlier layout needs a pin. Full SHAs per layout (the `VERSION` file at each):

| layout | `protobuf_ref` | what it is |
|---|---|---|
| alpha.1 | `5fd06d0c1307d021d51410bacfb224574e0511df` | `api-v2` just before the #235 merge |
| alpha.2 | `6834b2b009e7b9a598f2890b830efd3967136247` | #235 merge commit |
| alpha.5 | `0b22433bef7655042d49152670fbc0afad296e13` | #246 head. #246 never merged on its own; this commit is reachable only through the #247 merge |
| alpha.6 | `7e536f8dda59b940c2993d9f2e1ca38c68bb2dd8` | #247 merge commit (= `api-v2` as of 2026-12-09) |

For example, a LilyGo T-Display-S3 on the Arduino #1191 build speaks alpha.5,
so its jobs should pin the alpha.5 SHA (the controller's `display_add_i8080`
builder already defaults to `params.proto: alpha.5`, independently of the
broker's protos).

The `protomq_ref` default is still `displays-v2-testing`, which
`adafruit/protomq` `main` already contains. It flips to `main` after a bench
check on `main` (issue #26). To try `main` now, pass `"protomq_ref": "main"`.
The default is one controller setting, `HIL_FIRMWARE_BENCH_PROTOMQ_REF`
(`run/controller.env`), used by firmware-bench, controller-launched pytest-suite
brokers and the web Arduino WS Test form alike, so an operator can switch the
whole controller to `main` (or back) with a restart and no code change.

---

## Sending protobufs: generic sender, display builders, echo

`inject_protobuf` is the one stage for "send this message to the checked-in
DUT". Everything goes through the job's own protoMQ, so a message is encoded
with exactly the protos that broker imported (`protobuf_ref` for v2, protoMQ's
bundled `protobufs-v1` for v1) and published with `POST /api/echo`. Code:
`adapters/proto_send.py`, `adapters/ws_display_json.py`,
`adapters/protomq_launcher.py` (`SEND_JSON_JS`, `DECODE_FRAMES_JS`).

### Generic send: `message_type` + `payload_json`

Give any broker→device message by fully-qualified name and its JSON. protoMQ
validates every field first (unknown fields, wrong enum names, wrong value types
and two members of one oneof all fail the stage with the full field path, for
example `ws.display.B2D.add.descriptor.spi.pin_dcx: unknown field of
ws.display.SpiDescriptor (fields: spi, pinDc, pinSramCs, pinBusy, pinRst)`),
then wraps the message in its envelope by looking it up in the schema:

| `message_type` | sent as | topic |
|---|---|---|
| `ws.signal.BrokerToDevice` | itself | `<user>/ws-b2d/<uid>` |
| `ws.display.B2D`, `ws.i2c.B2D`, `ws.digital.B2D`, … | `BrokerToDevice.<field>` | `<user>/ws-b2d/<uid>` |
| `ws.display.Write`, `ws.i2c.Add`, … (one level down) | `BrokerToDevice.display.write`, … | `<user>/ws-b2d/<uid>` |
| `wippersnapper.signal.v1.DisplayRequest`, `…I2CRequest`, … | itself | `<user>/wprsnpr/<uid>/signals/broker/<sub>` |
| `wippersnapper.display.v1.DisplayWrite`, `wippersnapper.i2c.v1.I2CDeviceOutputWrite`, … | inside its `signals/broker/<sub>` request | same |

Field names are protobufjs camelCase (`pinSck`, `configDisplay`); snake_case
keys are accepted and mapped. Enums are names (`"DC_TFT"`) or numbers. A v2
send goes to the uid `verify_checkin` saw (or waits for a v2 check-in); a v1
send uses the v1 check-in uid (`verify_checkin` with `proto: v1` or `auto`
keeps it separately) or waits for one.

```json
{"type": "inject_protobuf",
 "message_type": "ws.display.B2D",
 "payload_json": {"write": {"descriptor": {"spi": {"spi": {"pinSck": "D36", "pinCs": "D42"}}},
                            "message": "Hello from the generic sender"}},
 "echo": true}
```

`payload_json` alone (no `message_type`) is still a whole
`ws.signal.BrokerToDevice`, and `payload_hex` still sends raw envelope bytes.

### Display builders: `kind: display_add | display_write | display_modify | display_remove`

Builders produce the JSON above for the common panels, then go through the
same encoder. `params.proto` picks the layout (`params.api: v2 | v1` is the
short form):

| `proto` | protos | Add | `DisplayProperties` field 5 | Write / Remove |
|---|---|---|---|---|
| `alpha.6` (**default**, `api: v2`) | `api-v2` @ `7e536f8` (#247) | `descriptor` oneof `spi` / `i2c`; `DC_*` classes | `optional hide_status_bar`, sent **only** when hiding | `{descriptor, message}` / `{descriptor}` |
| `alpha.5` | #246 head `0b22433` | `interfaceType`; `DISPLAY_CLASS_*`; SPI `bus` | plain `status_bar`, always sent | same |
| `v1` | protoMQ `protobufs-v1` (Wippersnapper_Protobuf `master`) | SPI TFT/EPD: `DisplayRequest.displayAdd` (driver **enum**); I2C OLED / char LCD / LED backpack: `I2CRequest.reqI2cDeviceInit` output device picked by **component name**, integer pins | n/a | by `name` (SPI) or I2C address |

**v1 I2C output devices are picked by component name**, not by driver chip:
released firmware (`WipperSnapper_I2C.cpp`) compares `i2c_device_name` with
its own list and answers anything else with `BUS_RESPONSE_UNSUPPORTED_SENSOR`.
For `api: v1` the builder sends one of these names and refuses others:

| `display_class` | v1 component names | v2 `driver` mapped for you |
|---|---|---|
| `char_lcd` | `chardisplay16x2`, `chardisplay20x4` | `charlcd` -> `chardisplay<columns>x<rows>` |
| `led_backpack` | `quadalphanum`, `7seg` | same names |
| `oled` (`ssd1306_config`) | `oled128x64default`, `oled128x64large`, `oled128x32default`, `oled128x32large`, `oled64x32default`, `oled64x32large`, `oled32x64large`, `fthrwingoled128x32`, `fthrwingoled128x32lg`; SH1107: `fthrwingoled128x64`, `fthrwingoled128x64lg` | `SSD1306` -> `oled<width>x<height>default`; `SH1107` -> `fthrwingoled128x64` |

A v1 Write is matched by I2C address only, so its `driver` is optional.
**Give `i2c.pin_scl` / `i2c.pin_sda` on the first I2C device Add after each
boot**: v1 firmware initialises I2C port 0 from that Add's `i2c_bus_init_req`
whenever the port is not up yet, so an Add without pins brings the bus up on
pins 0 / 0. The builder can't know which Add is first; giving the pins on
every Add is harmless.

`display_add_i8080` (hand-encoded i8080 for alpha.1 / alpha.2 / alpha.5) is
unchanged. alpha.1 / alpha.2 SPI and I2C displays have no builder: send them
with `message_type` + `payload_json`.

Builder params (snake_case; unknown keys fail the stage, naming the key). The
builder params are checked by `validate_stages`: at submit for MCP
`prepare_job` / `submit_job` and the web form, and for a plain `POST /v1/jobs`
when the job starts (after firmware staging, before the first stage runs):

| param | for | notes |
|---|---|---|
| `display_class` | add / modify (v1: all) | `tft`, `epd`, `oled`, `char_lcd`, `led_backpack` |
| `name`, `driver`, `panel` | add | `driver` passes through untouched for v2 (`ST7789`, `UC8151`, `SSD1306`, `charlcd`, `quadalphanum`, …); v1 SPI needs `ST7789` / `SSD1680` / `ILI0373`; v1 I2C needs a component name (table above) |
| `spi` | SPI panels | `{pin_sck (required), pin_mosi, pin_miso, pin_cs, pin_dc, pin_rst, pin_sram_cs, pin_busy}`. `pin_cs` is optional on every action alike: the firmware finds an SPI display by CS, and two CS-less descriptors name the same display, so a display added without CS is written / removed without CS. **v1:** pins must be `"D<n>"` (the firmware's `parsePin` turns anything else into -1); a TFT needs `pin_cs`, `pin_dc`, `pin_mosi`, `pin_sck` (`pin_rst`, `pin_miso` optional), an EPD `pin_cs`, `pin_dc` (`pin_rst`, `pin_sram_cs`, `pin_busy` optional); other keys are not sent |
| `i2c` | I2C panels | `{pin_scl, pin_sda, address, mux_address, mux_channel}`; `mux_channel` needs `mux_address` (v1: `{address, port, pin_scl, pin_sda, frequency}`, pins as `33` or `"D33"`) |
| `width`, `height`, `rotation`, `text_size` | TFT / OLED / EPD add | |
| `status_bar` / `hide_status_bar` | TFT / OLED / EPD add | default shown; alpha.6 sends `hideStatusBar: true` only to hide |
| `mode` | EPD add | `mono`, `grayscale4`, `tricolor`, `quadcolor` (alpha.6). The protos have all four, but firmware #1197 (`adopt-protobuf-247`) rejects every mode except `mono` / `grayscale4`, so a `tricolor` / `quadcolor` Add fails on the device |
| `rows`, `columns` | char LCD add | default 2 × 16 |
| `brightness`, `alignment` | LED backpack add | 0–15, `left` / `right` |
| `message` | write (required); add (optional initial write) | |
| `previous` | modify | old `{spi}` / `{i2c}` to remove (same key rules); default = the new one |

Write / Remove / Modify must carry the **same** `spi` / `i2c` block as the Add:
the firmware matches a display by its descriptor. A display builder also
checks the broker's imported `VERSION` and fails when it does not match the
layout (`alpha.6` needs `2.0.0-alpha.6`), so a mispinned job stops with a
message rather than sending bytes the firmware misreads
(`allow_layout_mismatch: true` overrides).

### Echo: `echo: true`

With `echo` the stage subscribes to the device's topics before publishing
(`<user>/ws-b2d/<uid>` + `<user>/ws-d2b/<uid>`, or `<user>/wprsnpr/<uid>/#` for
v1), waits `settle_s`, publishes, collects every frame for `timeout_s`, and
decodes them all with the job's protoMQ `decodeByTopic`. It logs:

```
PROTO_ECHO dir=b2d t=0.012s topic=hil/ws-b2d/<uid> type=BrokerToDevice {"display":{"add":{…}}}
PROTO_ECHO dir=d2b t=1.204s topic=hil/ws-d2b/<uid> type=DeviceToBroker {"error":{…}}
PROTO_SEND_VERDICT label=display_add published=true echoed=true replies=1 errors=1 api=v2 topic=…
```

and appends a record (`sent_json`, `sent_hex`, `echo`, `replies`, `errors`,
`broker_other`) to the **`proto-echo.jsonl`** job asset. The job `result` stays
the usual string; the echo evidence is these log lines and the asset.

`echo` takes `true` or `{timeout_s: 5, settle_s: 0.5, expect_reply: false,
fail_on_error: true}`. `timeout_s` defaults to 5 s, or 20 s for an EPD
display Add / Modify (`display_class: epd`): an e-paper init and first refresh
can take longer than 5 s before the firmware reports a failure, and a reply
after the window is missed (`errors=0`). An EPD Write carries no
`display_class`, so give it `echo: {timeout_s: 20}` yourself. Replies are tied
to the send: frames that arrive before the publish (other D2B traffic, a late
`ws.error` from an earlier stage) are dropped and logged as
`PROTO_ECHO ignored N frame(s) that arrived before the send`. After the
publish, only device frames that answer the sent message count as `replies`:
for v2 a `ws.error` for the sent component (a device error always; a component
error unless its SPI `pinCs` / I2C `address` differs from every one in the sent
message) or the same `DeviceToBroker` arm as the sent one (`i2c` scan ->
`i2c.probed`, `checkin` -> `checkin`), never an `*.event`; for v1 a frame on
`signals/device/<sub>` for the sent `signals/broker/<sub>`, except
`respI2cDeviceEvent`. Everything else in the window (telemetry, sensor events,
another display's error) goes to `broker_other`. A frame that could not be
decoded still counts as a reply. The
`proto-echo.jsonl` record is masked like the logs. The stage fails when the broker never delivered the
sent message, when `expect_reply` is set and the device said nothing, or when
the device answered with an error (unless `fail_on_error: false`): a v2
`ws.error`, a v1 `DisplayResponse` whose `displayAdded.didAdd` /
`displayRemoved.didRemove` is not true, or a v1 `I2CResponse` whose
`busResponse` is not `BUS_RESPONSE_SUCCESS` (`BUS_RESPONSE_DEVICE_INIT_FAIL`,
`BUS_RESPONSE_UNSUPPORTED_SENSOR`, ...). Each error in the record carries an
`error_reason`;
`soft: true` logs and carries on. **A v2 display Add / Write has no D2B
acknowledgement** (`DeviceToBroker` has no display arm), so "echoed, no
replies" is the normal v2 success; only failures come back. v1 answers with a
`DisplayResponse` / `I2CResponse`, so `expect_reply: true` suits v1.

### Smoke tests (copy-paste)

Feather ESP32-S3 Reverse TFT (ST7789 240×135 on SPI) Add + Write, alpha.6:

```json
{
  "target": {"device": {"id": "mcu-feather-esp32s3-revtft"}, "pool": "public"},
  "script": "firmware-bench",
  "params": {
    "firmware": {"path": "<path from POST /v1/firmware: an alpha.6 WipperSnapper build>"},
    "protobuf_ref": "7e536f8dda59b940c2993d9f2e1ca38c68bb2dd8",
    "window_minutes": 0,
    "stages": [
      {"type": "enter_bootloader"},
      {"type": "erase", "before": "no_reset", "after": "no_reset"},
      {"type": "flash", "offset": "0x0", "before": "no_reset", "after": "no_reset"},
      {"type": "verify", "before": "no_reset", "after": "no_reset"},
      {"type": "power_cycle"},
      {"type": "write_secrets_msc"},
      {"type": "power_cycle"},
      {"type": "verify_checkin", "proto": "v2"},
      {"type": "inject_protobuf", "kind": "display_add", "echo": true, "settle_s": 3,
       "params": {"display_class": "tft", "name": "tft0", "driver": "ST7789",
                  "panel": "adafruit-reverse-tft",
                  "spi": {"pin_sck": "D36", "pin_mosi": "D35", "pin_cs": "D42",
                          "pin_dc": "D40", "pin_rst": "D41"},
                  "width": 240, "height": 135, "rotation": 1, "text_size": 2}},
      {"type": "inject_protobuf", "kind": "display_write", "echo": true, "settle_s": 5,
       "params": {"spi": {"pin_sck": "D36", "pin_mosi": "D35", "pin_cs": "D42",
                          "pin_dc": "D40", "pin_rst": "D41"},
                  "message": "HIL generic sender\nReverse TFT S3 OK"}}
    ]
  },
  "secrets": {"IO_USERNAME": "hil", "IO_KEY": "hil", "WIFI_SSID": "free4all", "WIFI_PASSWORD": "password"},
  "timeouts": {"total_s": 1200}
}
```

Metro ESP32-S2 + 16×2 character LCD on the MCP23008 I2C backpack at `0x20`
(SDA GPIO33, SCL GPIO34), Add + Write, alpha.6:

```json
{
  "target": {"device": {"id": "mcu-metro-lcd-16x2"}, "pool": "public"},
  "script": "firmware-bench",
  "params": {
    "firmware": {"path": "<path from POST /v1/firmware: an alpha.6 WipperSnapper build>"},
    "protobuf_ref": "7e536f8dda59b940c2993d9f2e1ca38c68bb2dd8",
    "window_minutes": 0,
    "stages": [
      {"type": "enter_bootloader"},
      {"type": "erase", "before": "no_reset", "after": "no_reset"},
      {"type": "flash", "offset": "0x0", "before": "no_reset", "after": "no_reset"},
      {"type": "verify", "before": "no_reset", "after": "no_reset"},
      {"type": "power_cycle"},
      {"type": "write_secrets_msc"},
      {"type": "power_cycle"},
      {"type": "verify_checkin", "proto": "v2"},
      {"type": "inject_protobuf", "kind": "display_add", "echo": true, "settle_s": 3,
       "params": {"display_class": "char_lcd", "name": "charlcd16x2", "driver": "charlcd",
                  "i2c": {"pin_scl": "D34", "pin_sda": "D33", "address": 32},
                  "rows": 2, "columns": 16}},
      {"type": "inject_protobuf", "kind": "display_write", "echo": true, "settle_s": 5,
       "params": {"i2c": {"pin_scl": "D34", "pin_sda": "D33", "address": 32},
                  "message": "HIL generic send\nMetro S2 LCD OK"}}
    ]
  },
  "secrets": {"IO_USERNAME": "hil", "IO_KEY": "hil", "WIFI_SSID": "free4all", "WIFI_PASSWORD": "password"},
  "timeouts": {"total_s": 1200}
}
```

v2 pin strings
resolve by skipping the non-numeric prefix (`"D33"` → 33, firmware
`ws_helper_pins.h`), so `"33"` and `"GPIO33"` mean the same pin.

The controller cannot tell which layout a firmware speaks, only which protos
the broker imported. alpha.6 firmware: draft
adafruit/Adafruit_Wippersnapper_Arduino#1197, branch `adopt-protobuf-247`
(base `migrate-api-v2`), has `src/protos/VERSION` = `2.0.0-alpha.6`; build it
for the smoke jobs above. Its EPD support is `mono` / `grayscale4` only.
Firmware that speaks **alpha.5** (Arduino #1191-era
`display-proto-246` builds): add `"proto": "alpha.5"` to each stage's `params` and pin
`"protobuf_ref": "0b22433bef7655042d49152670fbc0afad296e13"`. **v1** firmware
(released WipperSnapper): `"api": "v1"` in `params`, `verify_checkin` with
`"proto": "v1"`. v1 has no `panel` or status bar (drop them; `driver: ST7789`
maps to the v1 enum), and its Write / Remove go by name or address, so give
them `display_class` plus `name` (SPI) or `i2c.address` (I2C). The char LCD
goes as an I2C output device (`I2CRequest`) named `chardisplay16x2` (the
builder maps `driver: charlcd` with 2 rows × 16 columns to it), and its Add
needs `i2c.pin_scl` / `i2c.pin_sda` when it is the first I2C device since
boot (see the v1 I2C table).

The `proto_send_stage` MCP tool builds these stages (and the `protobuf_ref`
pin) for `submit_job`'s `params.stages` and checks the display params; it does
not touch hardware.

### Pinning protos per job vs syncing a persistent broker

- **Per-job broker (firmware-bench, and pytest-suite with
  `params.protomq.launch_on: controller`)**: set `params.protobuf_ref` (full
  SHA, see the table above) and optionally `params.protomq_ref`. The job clones,
  imports and builds that pair; `BUILD_SOURCE` / `PROTOBUF_IMPORT_VERDICT` in
  `protomq.log` record what was used. A stage may assert it with
  `"protobuf_ref": "7e536f8"` (prefix or ref name); a mismatch fails the stage
  (one broker per job, so a stage cannot switch protos).
- **Persistent broker** (a long-lived protoMQ checkout such as the Tachyon's
  `PROTOMQ_PATH`, see `tachyon-setup-and-resume.md`): nothing re-imports it per
  job. Sync it by hand when the firmware's layout changes: check out the
  wanted ref in the sibling `../Wippersnapper_Protobuf`, then in the protoMQ
  checkout run `npm run import-protos && npm run build-web` and restart the
  broker. `cat ../Wippersnapper_Protobuf/VERSION` must match the firmware's
  `src/protos/VERSION`.
- The v1 protos are **not** re-imported: protoMQ ships `protobufs-v1/bundle.json`
  (no `protobufSourceV1` in `.env.example.json`). Pick a `protomq_ref` whose
  bundle matches the v1 firmware.

---

## Timeouts

| knob | where | default | purpose |
|---|---|---|---|
| `timeouts.total_s` | job | 1800 (non-interactive) | hard ceiling; **not** applied to `firmware-bench` (interactive — its lease owns the deadline) |
| `params.window_minutes` | job | 10 | how long `firmware-bench` holds the device after the pipeline |
| `checkin_timeout_s` | stage | 120 | wait for the DUT to check in |
| `observe_s` | `inject_pixelwrite` | 30 | watch window for a reboot after firing |
| `disappear/reappear_timeout_s` | `power_cycle` | 10 / 30 | await USB node vanish / re-enumerate |

A generous job-level deadline (≈30 min) is deliberate so a *slow* reboot/checkin
isn't missed; tighten it (≈5 min) for quick smoke tests that neither build
firmware nor wait on a long reboot. Where possible, run validation **after** the
capture has finished rather than racing the live stream — unless the DUT-host
itself runs the suite (rather than a CI script grepping log output).

---

## Cameras & ROIs

The controller proxies bench cameras and can crop a per-device region of interest
(ROI) out of a frame — e.g. a DUT's display for visual checks.

### ROIs are frame-relative

An ROI is stored as pixel coords `(x, y, w, h)` **plus the frame size it was drawn
on** (`roi_frame_width`, `roi_frame_height`). Consumers scale every coord by
`actual_capture_dims / roi_frame_dims`, so the same ROI is valid against any
resolution. This matters because the bench Pi camera-server serves two sizes: a
fast **warm** frame (e.g. `2328×1748`) and a sensor-native **full** still (e.g.
`4656×3496`, exactly 2× here). An ROI drawn on the warm frame is auto-scaled when
you ask for the full-res crop. Legacy ROIs with no recorded frame size are
back-filled (from the warm frame) the first time a full-res crop is requested.

### Endpoints

| method | path | purpose |
|---|---|---|
| `GET` | `/v1/cameras` · `/v1/cameras/{id}` | list / detail (now includes `resolution_w/h`) |
| `GET` | `/v1/cameras/{id}/snapshot` | one JPEG from the camera's primary stream |
| `GET` | `/v1/devices/{id}/camera` | camera assignment + ROI (incl. `roi_frame_width/height`) |
| `PUT` | `/v1/devices/{id}/camera/roi` | set a manual ROI |
| `DELETE` | `/v1/devices/{id}/camera/roi` | clear the ROI |
| `GET` | `/v1/devices/{id}/camera/snapshot?res=&pad=` | ROI-cropped frame |
| `POST` | `/v1/devices/{id}/camera/calibrate` · `…/calibrate/save` | QR auto-detect ROI (propose / save) |

**`PUT …/camera/roi`** body: `{x, y, w, h, frame_width?, frame_height?}`. Omit
`frame_width/height` and the controller detects them from a live snapshot so the
ROI stays scalable. Calibrate/save records the frame it detected on automatically.

**`GET …/camera/snapshot`** query params:
- `res=warm` (default) — crop the fast warm frame (back-compatible).
- `res=full` — crop the sensor-native still and scale the ROI from
  `roi_frame_*`. Far sharper; ~1–2 s on a Pi (reconfigures to still mode).
- `pad=<0..2>` — grow the ROI box by this fraction on each side (default 0).

```bash
# Sharp crop of a DUT's display, straight from the API:
curl -H "Authorization: Bearer $TOK" \
  "$BASE/v1/devices/mcu-feather-eink-29-rbw/camera/snapshot?res=full&pad=0.05" \
  -o eink.jpg
```

> Be gentle with `res=full` on weak hosts (e.g. a Pi Zero 2 W): the 16 MP
> still-mode reconfigure is heavy and wedges if hammered. Capture one-shot — don't
> poll it in a tight loop.


## Bridges: discovery and capabilities (`/v1/bridges`)

Contract: esp-usbip-bridge `docs/bridge-discovery-and-capabilities.md`.
Bridges on API 1.0+ serve `GET /api/capabilities` (`api_version`, `fw`,
`board` incl. base `mac`, `network`, `limits`, `features: {name: {version}}`) and
advertise `_esp-usbip._tcp` (port 80, TXT `product=esp-usbip-bridge`, `api`,
`fw`, `target`, `board`, `mac`, `caps`, `auth`) over mDNS, and tag their
`_usbip._tcp` with the DNS-SD subtype `_esp-usbip-bridge`. A bridge answering **404** there is
**pre-1.0**: only `/api/info` and its device list are used. The controller
decides what to offer from **feature versions** (`flash_esp >= 1`, …) and
`available: false`, never from the firmware commit; an API major other than 1
gates every feature off.

| Method | Path | |
|---|---|---|
| GET | `/v1/bridges` | every bridge host with its cached capabilities view |
| GET | `/v1/bridges/{host_id}/capabilities[?refresh=true]` | one host (re-fetched when older than 5 min or asked) |
| GET | `/v1/bridges/discover[?timeout_s=3]` | browse `_esp-usbip._tcp` + `_esp-usbip-bridge._sub._usbip._tcp` (bridges that only advertise USB/IP) + `_i2c-strand._tcp`; confirm each bridge with `GET /api/capabilities` and each strand mux with `GET /api/status`; return bridge **proposals** and `strand_muxes`; read-only |
| POST | `/v1/bridges/probe` `{"address"}` | add-by-address: same check, one proposal (works across Tailscale) |
| POST | `/v1/bridges/apply` `{"address", "host_id"?, "token_env"?, "role"?, "capabilities"?}` | re-checks, then creates **one** `esp-usbip-bridge` host for a `new` proposal; 409 when it matches an existing host or the id is taken, 422 when it does not confirm |

Proposal `action`: `new` (apply creates the host; suggested id = the bridge's
hostname, address = **`<hostname>.local`** when that resolves on the controller,
else the IP; `ip` is informational), `known` (matches a host whose address still
reaches it — a host addressed by `.local` name stays known whatever IP the name
resolves to today), `moved` (the host's address no longer reaches it:
`move_reason` says an IP it does not answer at, a name that stopped resolving, or
a name now answered by a different base MAC — shown, never changed),
`unconfirmed` (advertised or typed but the check failed). A bridge that
**renamed itself** (same base MAC, new hostname — e.g. firmware's
`usbip-<chip>-<6 hex>` default replacing `usbip-<6 hex>`) is `known` with
`renamed_from`; if its host still points at the old `.local` name the proposal
suggests the new one in `note`. No naming scheme is assumed anywhere: hostnames
come from the bridge (SRV/TXT, `board.hostname`), identity from the base MAC. Matching
order: base MAC (from the host's cached capabilities), hostname, address. One
bridge seen on several interfaces is one proposal. Discovery never adds,
removes or disables hosts; hosts not seen are listed in `not_seen` and left
alone (the controller's LAN link flaps; multicast does not cross Tailscale).
`discover`/`probe` need `inventory:read` + all pools, `apply` needs
`inventory:write`; the capabilities reads need only a bearer token.

**Bridges are addressed by mDNS name** (`usbip-s31-d19bee.local`) so DHCP lease
changes don't matter. The controller resolves `.local` through the system
resolver (nss-mdns: `hosts: files mdns4_minimal [NOTFOUND=return] dns`) for its
HTTP calls, and resolves the name itself before `usbip attach -r` so the USB/IP
receiver host gets an IPv4 and needs no nss-mdns of its own (if the controller
cannot resolve it, the name is passed through). A controller without nss-mdns
gets IP-addressed proposals with a note.

Answers whose TXT `product` names another product are skipped; `product=esp-usbip-bridge` marks a bridge, still confirmed with `/api/capabilities`. One bridge's `_esp-usbip._tcp` and `_usbip._tcp` answers are one proposal (MAC, else hostname).

**Strand muxes** (`_i2c-strand._tcp`, TXT `product`, `api`, `mux`, `groups`, `duts`, `path=/api`, `mac`, `caps`): both the bridge's built-in ADG729/728 mux (`product=esp-usbip-bridge`) and the CircuitPython mux box (`product=sbc-dut-analog-mux`) speak the same strand-mux API.

| `action` | meaning |
|---|---|
| `link` | bridge mux whose base MAC matches a bridge host: apply creates one aux with `interface: bridge:<host_id>` (shares the host's URL + token) — never a second host or device |
| `needs_bridge_host` | bridge mux with no bridge host of that MAC yet: apply the bridge proposal first |
| `new` | mux box not in `auxes`: apply creates an `i2c_strand_mux` aux at `http://<hostname>.local:<port>` (IP when the name doesn't resolve), recording its MAC (`auxes.discovered_mac`) |
| `known` | an aux already points at it (bridge link / same MAC / same address) |
| `unconfirmed` | `GET /api/status` did not answer |

`POST /v1/bridges/strand-muxes/apply {"interface", "aux_id", "model"?, "mac"?}` re-confirms `/api/status` and creates **one** aux (409 when an aux already uses that interface or MAC). Discovery and apply never change strand routing or existing strands: point a strand's `mux_aux` at the aux yourself.

mDNS browsing uses python `zeroconf` (`pip install -e '.[discovery]'`), else
`avahi-browse -rpt` when on PATH, else it reports `method: unavailable` and
add-by-address still works. The capabilities cache lives on the host row
(`bridge_caps_*` columns, runtime only, never seeded → no topology drift); a
failed fetch keeps the last good document marked stale and never changes the
host's status. Web UI: **Twins → Bridges** (`/ui/twins/bridges`); host and
USB-IP pages show `api_version`, fw, board and features.

## Physical digital twins

The additive administrative `/v1/twins` API records physical identities, observations,
owned ports, logical-slot replacement history, and physical connections. See
[digital-twins.md](digital-twins.md) for contracts, conservative reconciliation, auth,
and the offline import command. Existing job and topology APIs retain their behavior.
