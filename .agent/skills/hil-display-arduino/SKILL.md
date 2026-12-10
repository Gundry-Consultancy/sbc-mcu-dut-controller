---
name: hil-display-arduino
description: "Run a real-hardware (HIL) display/sequence proof for a WipperSnapper *Arduino firmware* board via the usbip-hil-controller's firmware-bench path — flash a combined image to a real MCU, confirm a v2 broker check-in, inject a display Add/Write (and/or other components) over the broker, and capture a camera proof of the lit panel. Use when adding/verifying on-board display support (i8080/SPI ST7789, ILI9341, SSD1306, EPD…) on a real Arduino board (ESP32-S3 etc.), driving it through .github/scripts/hil_display_test.py with a spec under .github/scripts/specs/, and surfacing serial/protomq/command logs + a visual proof in the PR. This is the MCU FIRMWARE path — NOT the python-snapper/Blinka path (that is the controller's hil-display-pytest skill), and NOT for authoring a brand-new controller stage (see the controller's hil-author-test skill)."
---

# hil-display-arduino

Prove a WipperSnapper **Arduino firmware** display works on real hardware and
attach the evidence (camera image + logs) to the PR. The device under test is a
real MCU on a HIL bench; the controller flashes it, stands up a broker, drives a
test sequence, and a CSI camera photographs the lit panel.

The whole test is **data**: a JSON spec describes the sequence, and
[`.github/scripts/hil_display_test.py`](../../../.github/scripts/hil_display_test.py)
turns it into a controller `firmware-bench` job. Adding a board/display/flow
means writing a spec, not editing the driver.

## The shape of a run

1. **Build + merge firmware.** `pio run -e <board_env>` then merge with the
   board's tinyuf2 bootloader so the FATFS provisioning volume persists secrets:
   `esptool merge_bin -o combined.bin 0x0 bootloader.bin 0x8000 partition-table.bin
   0xe000 boot_app0.bin 0x10000 firmware.bin 0x410000 tinyuf2.bin`. The
   `0xe000 boot_app0.bin` is essential — it marks ota_0 active so the board boots
   WipperSnapper, not the tinyuf2 factory app. (See
   [`.github/workflows/hil-lilygo-display.yml`](../../../.github/workflows/hil-lilygo-display.yml)
   for the exact build+merge steps.)
2. **Write/choose a spec** under `.github/scripts/specs/`. See
   `specs/lilygo_t_display_s3.json` as the template.
3. **Run the driver** (needs `HIL_API_BASE`+`HIL_API_TOKEN`; the runner must reach
   the controller's LAN IP — use a self-hosted bench runner):
   ```bash
   python3 .github/scripts/hil_display_test.py \
     --combined combined.bin \
     --spec .github/scripts/specs/<board>.json \
     --out-dir hil-out
   ```
4. **Read the proof** in `hil-out/`: `hil-report.md` (the PR report),
   `hil-run.log` (controller command transcript), `serial.log`, `protomq.log`,
   and the capture JPEG. Exit 0 ⇔ check-in OK + every inject published + every
   capture produced an image.

## Spec format

```jsonc
{
  "device": "mcu-<board>-hil006",       // controller device id
  "uid": "<boardId><macUID>",           // WS device uid (the broker topic suffix)
  "camera_url": "http://rpi-hil006:8080/",
  "window_minutes": 12,
  "sequence": [
    { "step": "display_add", "interface": "i8080", "name": "tft", "driver": "ST7789",
      "data_pins": ["D39","D40","D41","D42","D45","D46","D47","D48"],
      "cs": "D6", "dc": "D7", "rst": "D5", "wr": "D8", "rd": "D9",
      "width": 320, "height": 170, "rotation": 1, "text_size": 2, "status_bar": true,
      "proto": "alpha.5" },
    { "step": "display_write", "name": "tft", "message": "line1\nline2" },
    { "step": "capture", "exposure_us": 32000, "gain": 3.0,
      "roi": [1270,770,235,135,2304,1296], "out": "/tmp/hil-display-capture.jpg" }
  ]
}
```

Step kinds (each takes optional `settle_s`):
- **`display_add`** — `interface: i8080` uses the controller's
  `display_add_i8080` builder. For SPI / I2C panels use an `inject` /
  `component_add` step with the controller's `kind: display_add` (+
  `display_write` / `display_modify` / `display_remove`) and builder `params`
  (see "SPI / I2C displays" below). **Companion change:** the firmware repo's
  `hil_display_test.py` must pass those kinds and params (and `echo`,
  `message_type` + `payload_json`) through to the stage; until it does, submit
  the stages directly (controller `docs/api.md` "Sending protobufs"). i8080 pins: `data_pins` (D0..D7), `cs`, `dc`,
  `rst`, `wr`/`rd` (`pin_write`/`pin_read`; the builder refuses `alpha.1` without `wr`,
  as that firmware rejects the Add). `status_bar` always means "show the bar" (default `true`).
- **`proto`** (on `display_add`, passed to the builder as `params.proto`) — the
  wire layout of the flashed firmware's `display.proto`, named after its
  `src/protos/VERSION`. The controller cannot detect it; pick it per build:

  | `proto` | Protobuf source / firmware | i8080 tag | `backlight` / `power` | field 5 of `DisplayProperties` | Write |
  |---|---|---|---|---|---|
  | `alpha.1` | `api-v2` 5fd06d0c13 / `migrate-api-v2` 317d8807, UAT #1114 | 6 | sent (`Add` 11 / 12) | `status_bar` | by `name` |
  | `alpha.2` | Protobuf#235 / Arduino #1170 | 4 | sent | `status_bar` | by `name` |
  | `alpha.5` (default) | Protobuf#246 (head `0b22433`) / Arduino #1191 | 4 | dropped (board defines) | `status_bar` (plain bool) | by descriptor |
  | `alpha.6` | Protobuf#247, merged to `api-v2` as `7e536f8` | **none**: refused | n/a | `optional hide_status_bar` (inverted) | n/a |

  **Protobuf#247 has no i8080 encoding.** It comments out the board-fixed
  interfaces (`TtlRgb666Descriptor`, `I8080Descriptor`, `DsiDescriptor`;
  `Descriptor` tags 3/4/5) until a later protobuf PR reintroduces them as a
  repeated pin list. So `proto: alpha.6` fails the `display_add_i8080` stage
  with a clear error, and the i8080 builder will change again with that PR.
  #247's `hide_status_bar` polarity (field 5, true = hide) still applies to every
  SPI/I2C display Add under #247: `encode_display_properties(..., proto="alpha.6")`
  omits field 5 when the bar is wanted and sends `hide_status_bar = true` only
  for `"status_bar": false`, so a bar is never hidden by accident.
  Set `backlight_inverted` / `power_inverted` for active-low rails (alpha.1/2
  only). An unknown value fails the stage.
  **Companion change:** the firmware repo's `hil_display_test.py` must forward
  `proto` into the stage params (at `migrate-api-v2` it forwards only the pin /
  geometry keys), so until it does every spec gets the default `alpha.5`.
- **`display_write`** — `{name, message}`; `name` picks the earlier
  `display_add` step. For `alpha.5` the Write is
  `ws.display.Write{descriptor=1, content.message=2}`, identifying the display
  by its `Descriptor` (i8080: `{i8080=4 {pin_cs=9}}`, as the firmware matches
  i8080 displays on cs only). For `alpha.1`/`alpha.2` it is
  `Write{name=1, message=3}`. The controller's
  `ws_display_inject.build_display_write_i8080(cs=, message=, name=, proto=)`
  builds either.
- **`component_add`** / **`inject`** — any `ws.signal.BrokerToDevice`. Give a
  controller builder `kind` + `params` (e.g. add an I2C sensor between display
  writes for a fuller test, once a builder exists) **or** raw `payload_hex`.
- **`capture`** — camera proof: `exposure_us`, `gain`, `roi`
  `[x,y,w,h,frame_w,frame_h]`, `focus_lock`, `white_balance`, `out`.

The driver always prepends the flash/secrets/check-in prologue
(`enter_bootloader → erase → flash → power_cycle → write_secrets_msc →
power_cycle → verify_checkin`); set `"skip_flash": true` to re-use an
already-flashed board.

## SPI / I2C displays: controller builders (v2 alpha.6 default, v1 compat)

The controller's `inject_protobuf` builds display messages as JSON and has the
job's protoMQ encode them with the protos it imported, so a wrong layout fails
by field name instead of painting garbage (full reference: controller
`docs/api.md` "Sending protobufs"). `params.proto`: `alpha.6` (default,
Protobuf#247 = `api-v2` `7e536f8`), `alpha.5` (#246 head `0b22433`), or `v1`
(released firmware; `params.api: v1` works too). Pin the job's
`params.protobuf_ref` to the same layout; the builder refuses a broker whose
`VERSION` differs.

- Add: `display_class` (`tft` / `epd` / `oled` / `char_lcd` / `led_backpack`),
  `name`, `driver` (passed through untouched for v2: `ST7789`, `UC8151`,
  `SSD1306`, `charlcd`, `quadalphanum`, ...), optional `panel`, one bus block:
  `spi {pin_sck (required), pin_mosi, pin_miso, pin_cs, pin_dc, pin_rst,
  pin_sram_cs, pin_busy}` or `i2c {pin_scl, pin_sda, address, mux_address,
  mux_channel}`, then `width` / `height` / `rotation` / `text_size` /
  `status_bar` (TFT, OLED, EPD + `mode`), `rows` / `columns` (char LCD) or
  `brightness` / `alignment` (LED backpack). alpha.6 sends `hide_status_bar`
  only when `status_bar: false`.
- Write / Remove / Modify: the **same** `spi` / `i2c` block as the Add (the
  firmware finds an SPI display by `pin_cs`; a display added without CS is
  written / removed without CS), plus `message`. v1 SPI pins are `"D<n>"`.
- `echo: true` on the stage logs the broker's decoded view
  (`PROTO_ECHO`, `PROTO_SEND_VERDICT`) and saves `proto-echo.jsonl`. A v2
  display gets no D2B ack; a `ws.error` reply fails the stage.

Reverse TFT S3 (ST7789 240x135) and a Metro S2 16x2 char LCD (MCP23008 @ 0x20):

```json
{"type": "inject_protobuf", "kind": "display_add", "echo": true, "settle_s": 3,
 "params": {"display_class": "tft", "name": "tft0", "driver": "ST7789",
            "spi": {"pin_sck": "D36", "pin_mosi": "D35", "pin_cs": "D42",
                    "pin_dc": "D40", "pin_rst": "D41"},
            "width": 240, "height": 135, "rotation": 1, "text_size": 2}}
{"type": "inject_protobuf", "kind": "display_write", "echo": true,
 "params": {"spi": {"pin_sck": "D36", "pin_mosi": "D35", "pin_cs": "D42",
                    "pin_dc": "D40", "pin_rst": "D41"}, "message": "Hello\nHIL"}}
{"type": "inject_protobuf", "kind": "display_add", "echo": true, "settle_s": 3,
 "params": {"display_class": "char_lcd", "name": "lcd", "driver": "charlcd",
            "i2c": {"pin_scl": "D34", "pin_sda": "D33", "address": 32},
            "rows": 2, "columns": 16}}
{"type": "inject_protobuf", "kind": "display_write", "echo": true,
 "params": {"i2c": {"pin_scl": "D34", "pin_sda": "D33", "address": 32},
            "message": "Hello\nMetro S2"}}
```

Each line above is one stage object (JSON Lines); put them in the job's
`params.stages` array. alpha.6 firmware to run them on: draft Arduino #1197,
branch `adopt-protobuf-247` (`src/protos/VERSION` = `2.0.0-alpha.6`). Its EPD
support is `mode: mono` / `grayscale4` only; `tricolor` / `quadcolor` exist in
the protos but the firmware rejects them.

v1 firmware: `"api": "v1"` in each `params` (SPI TFT/EPD become
`DisplayRequest` with the driver enum, Write/Remove by `name`; char LCD / LED
backpack / OLED become v1 I2C output devices), and `verify_checkin` with
`"proto": "v1"`. v1 picks an I2C output driver by **component name**, not
chip: `chardisplay16x2` / `chardisplay20x4`, `quadalphanum` / `7seg`,
`oled128x64default`, `oled128x32default`, `fthrwingoled128x64` (SH1107), ...
(full list: controller `docs/api.md`, "v1 I2C output devices"). The builder
maps `charlcd`, `SSD1306` and `SH1107` to those names and refuses anything
else. Give `i2c.pin_scl` / `pin_sda` on the first I2C Add after boot: v1
initialises the bus from that Add, and without pins it uses pins 0 / 0.

## Camera proof gotchas (hard-won)

- A **bright self-lit TFT on a dark bench** is crushed to near-black by
  auto-exposure. Use a long manual exposure: a 170×320 i8080 ST7789 reads well at
  **`exposure_us: 32000, gain: 3.0`** (6000/1.0 came out black).
- **Lock focus.** `focus_lock` (default on) pins the autofocus-converged dioptre
  before the grab — continuous AF drifts mid-still and blurs text.
- **White balance is post-only.** The camera-server ignores `awb`/`colour_gains`;
  the `capture_display` stage white-patch-balances off the lit text.
- **ROI is frame-relative.** `?full=1` returns the sensor-native frame (4608×2592
  on the rpi-hil006 imx708) while ROIs are calibrated against the warm 2304×1296
  frame — always include `frame_w,frame_h` in the ROI so it scales.

## CI / PR report

The driver's logging **conforms to the `hil-test-suite.yml` convention** (PR
#930's `hil-lib.sh`): it polls the job to terminal so firmware-bench's
auto-registered `serial.log`/`protomq.log`/`flash.log` (`kind=log`) assets and
the capture (`kind=file`) are downloadable, saves them as
`hil-out/<target>-<label>-<type>.log`, and appends a section to a shared
`hil-out/comment.md`:

- a result row (check-in / injects / capture),
- the **visual proof** image (hosted on the `hil-proof` release),
- a **serial.log** proof window (from boot to just after the matched evidence
  phrase) and a **protomq.log** window **time-aligned** to it (shared UTC-ms
  clock), exactly like `append_proof`,
- an invocation + submitted-stages block (process + args + the controller plan).

`hil-lilygo-display.yml` (workflow_dispatch) builds+merges, runs the driver,
uploads per-type log artifacts, hosts the proof image, and — when given a
`pr_number` — posts `comment.md` as a new PR comment per run. Point `spec` at
any spec to reuse it for another board. When the #930 suite reaches
`migrate-api-v2`, this driver drops into `hil-test-suite.yml` as one more test
step (it already emits the suite's `comment.md` + log-naming convention).

## Related skills (in the controller repo, `usbip-hil-controller`)

These live in the bench controller repo (separate repo); reference them when the
work crosses into controller territory. If you have that repo checked out, you
can `@`-import the file; otherwise read it there.

- **`hil-author-test`** (`.claude/skills/hil-author-test/SKILL.md`) — authoring a
  `firmware-bench` test + stages (this skill's controller-side counterpart; its
  "Visual verification" section documents the `capture_display` stage).
- **`hil-display-pytest`** (`.claude/skills/hil-display-pytest/SKILL.md`) — the
  **python-snapper/Blinka** display path (host runs WipperSnapper-Python against
  a real panel), for when the DUT is an SBC rather than an MCU.
