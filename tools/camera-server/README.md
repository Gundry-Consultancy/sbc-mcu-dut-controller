# HIL Camera Snapshot Server

A small HTTP server that keeps a camera pipeline warm and serves fresh JPEG snapshots or an MJPEG stream. Pluggable backends keep it portable across libcamera Pi CSI sensors, UVC webcams, and future stacks.

## Endpoints

| Path                | Response                                                                 |
|---------------------|--------------------------------------------------------------------------|
| `GET /`             | `image/jpeg` — latest frame from the warm pipeline (sub-100ms when warm) |
| `GET /?full=1`      | `image/jpeg` at sensor-native resolution (reconfigures pipeline; ~1-2s). Add `&exposure=<us>&gain=<x>` to pin manual exposure/gain for that still — self-lit panels fool auto-exposure. The still is verified against its frame metadata (`503` if the sensor never applied it); `X-Exposure-Us` / `X-Analogue-Gain` report what was used. |
| `GET /stream`       | `multipart/x-mixed-replace` MJPEG stream (record + split frames client-side) |
| `GET /health`       | JSON: backend, AF, lens state, illuminator state                         |
| `POST /lens`        | `{"mode": "auto"\|"manual", "position": float}` — override continuous AF |
| `POST /illuminator` | `{"brightness": 0..255}` — drive the NeoPixel ring                       |

## Backends

| Name        | Hardware                          | AF                                | Deps                        |
|-------------|-----------------------------------|-----------------------------------|-----------------------------|
| `picamera2` | Pi CSI sensors via libcamera      | Continuous AF (full range)        | `python3-picamera2`         |
| `v4l2`      | UVC webcams via OpenCV/V4L2       | UVC `focus_auto` if exposed       | `python3-opencv`            |

`--backend auto` (default) tries each in order and uses the first that opens. Force a specific backend with `--backend picamera2` or `--backend v4l2`.

## Install on a camera host

Pi CSI host (e.g. rpi-displays):

```bash
sudo apt install -y python3-picamera2
git clone https://github.com/Gundry-Consultancy/sbc-mcu-dut-controller.git ~/usbip-hil-controller

# IMX519 only: graft the AF block into libcamera's tuning file. Upstream
# omits it even though the IPA library has the AF algorithm compiled in.
sudo python3 ~/usbip-hil-controller/tools/camera-server/tuning/imx519-af-patch.py

sudo cp ~/usbip-hil-controller/tools/camera-server/hil-camera.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hil-camera
```

UVC webcam host:

```bash
sudo apt install -y python3-opencv v4l-utils
# then the same systemd steps; --backend auto picks v4l2 when picamera2 isn't installed
```

### Keeping the deployment in sync

The service runs from `/home/pi/hil-camera-server` (see `hil-camera.service`), but
the canonical source is this repo's `tools/camera-server/`. **Don't hand-edit the
deployed copy** — that drifts as untracked in-place edits. Push the repo version
with the deploy helper instead, from any checkout that can SSH the host (the
controller reaches the CSI hosts directly):

```bash
scripts/deploy-camera-server.sh rpi-hil006     # [pi@]<host>
```

It backs up `/home/pi/hil-camera-server`, untars the repo's **runtime code**
(`server.py`, `backends/`, `illuminators/`, `tuning/`) over it, restarts
`hil-camera.service`, and prints `/health`. It deliberately does **not** sync
`README.md` or `hil-camera.service`: the systemd unit is **host-specific** —
hosts without a NeoPixel ring (e.g. **rpi-hil006**, imx708) run with
`--no-neopixel` in `ExecStart`, so manage the unit per host and keep that flag.

## CLI

```
server.py [--port 8080] [--backend auto|picamera2|v4l2]
          [--device /dev/video0] [--camera-num 0]
          [--width 0] [--height 0] [--fps 5] [--jpeg-quality 85]
          [--neopixel-pin D18] [--neopixel-count 32] [--no-neopixel]
          [--max-brightness 255]
```

The usual way to install all of this on a Pi bench host is `scripts/setup-hil-host.sh`
with `HIL_CAMERA_SERVER=1` (plus `HIL_CAMERA_OVERLAY=imx519` and
`HIL_CAMERA_NEOPIXEL=1 HIL_NEOPIXEL_PIN=… HIL_NEOPIXEL_MAX_BRIGHTNESS=…` as needed);
it writes the host-specific `hil-camera.service`.

## Illuminator (NeoPixel ring)

The server can drive a NeoPixel ring attached to the host — useful for lighting the DUTs uniformly when the camera is in a dark enclosure. Wiring assumption is an Adafruit STEMMA 3-pin connector (GND / +V / signal) on the eInk Bonnet or similar; the signal line lands on a Pi GPIO that's configurable per host.

- `--neopixel-pin D18` — Blinka board pin name. `rpi_ws281x` only supports a fixed set: **D12, D13, D18, D19, D21** (PWM/PCM) and **D10** (SPI). Other pins (including D5/D6 on common Adafruit bonnets) fail at `ws2811_init` with "Selected GPIO not possible" — bridge the ring's signal line to one of the supported GPIOs.
- `--neopixel-count 32` — pixel count in the ring; 12/16/24/32 are common.
- `--no-neopixel` — force-disable; useful on hosts without the ring or when running unprivileged.
- `--max-brightness 255` — host-wide ceiling (0..255) every `POST /illuminator` is clamped to, whatever the client asks for; e.g. `102` keeps a ring at ≤ 40%. Defaults to `$HIL_NEOPIXEL_MAX_BRIGHTNESS`, else 255. `/health` reports it as `illuminator.max_brightness`.

The default `neopixel` library uses DMA/PWM and requires root, and the PWM pins (D12/D13/D18/D19) share the PWM block with the onboard analog audio (`dtparam=audio=off`). `setup-hil-host.sh` with `HIL_CAMERA_NEOPIXEL=1` handles all of it: it installs `adafruit-blinka`, `adafruit-circuitpython-neopixel` and `rpi_ws281x` into `/opt/hil/venv`, runs the unit as root from that venv (system site packages keep apt's `picamera2` importable), disables onboard audio for PWM pins, and passes `HIL_NEOPIXEL_PIN` / `HIL_NEOPIXEL_COUNT` / `HIL_NEOPIXEL_MAX_BRIGHTNESS`. (`neopixel_spi` on GPIO10 would stay unprivileged but is not wired in this server.)

Example — rpi-hil003 (rpi-displays replacement, ring on GPIO13, 40% cap):

```bash
sudo HIL_CAMERA_SERVER=1 HIL_CAMERA_OVERLAY=imx519 HIL_CAMERA_NEOPIXEL=1 \
     HIL_NEOPIXEL_PIN=D13 HIL_NEOPIXEL_MAX_BRIGHTNESS=102 HIL_SOLENOID_HUB=1 \
     bash scripts/setup-hil-host.sh pi ~/rpi-hil-fleet.pub
```

## `/?full=1` snapshot

The warm-pipeline `/` snapshot serves from the largest full-FoV mode the sensor can sustain continuously (2328×1748 on the IMX519). For sensor-native resolution (4656×3496 on the IMX519) call `GET /?full=1` — the server briefly stops the video pipeline, configures a still capture at native resolution, takes one shot, then restores the video pipeline. Expect 1–2 seconds per call. AF / lens state is preserved across the reconfigure.

`--width 0 --height 0` (the default) means "use the camera's native resolution". For picamera2 backends the raw stream is always pinned to the sensor's full resolution so FoV stays full even when `--width/--height` are dialled down for lower bandwidth — without this, libcamera silently picks a centre-cropped sensor mode to match smaller main-stream sizes (the IMX519 at 1280×720 reads only the middle ~55%×41% of the active area).

### Manual exposure / gain (self-lit panels)

Self-lit panels on an otherwise dark bench fool auto-exposure: a TFT is
crushed to near-black, and a backlit character LCD is blown out to white (AE
stretches the still to ~250 ms / gain 6 for the dark box). Pass
`GET /?full=1&exposure=<microseconds>&gain=<analogue>` to pin manual sensor
controls for that one still (`gain` defaults to 1.0).

`exposure` must be a finite number in `(0, 2000000]` microseconds (2 s,
`MAX_EXPOSURE_US` in `server.py`) and `gain` a finite positive number;
anything else returns **400**. The cap exists because a manual still holds
the camera for roughly four frames of the exposure: the warm `/` stream
stops meanwhile, and the controller's `capture_display` gives up after 40 s.

How the server applies it (picamera2 backend):

- The controls go into the **still configuration**, so libcamera applies them
  from the first frame at `start()`. On libcamera >= 0.5 (no `AeEnable`) the
  backend sends `ExposureTimeMode`/`AnalogueGainMode = Manual` instead.
  Requested values are clamped to the sensor's advertised range.
- Frames are checked against their metadata and discarded until one was
  exposed at the requested values (10% tolerance; the sensor quantises, e.g.
  1500 -> 1495 us). If none arrives within ~4 s the request fails with **503**
  rather than returning an auto-exposed frame. Exposures below the sensor
  minimum are raised to it; long exposures are not clamped (the advertised
  max is the video mode's), so an impossible one also gives 503.
- The response carries `X-Exposure-Us`, `X-Analogue-Gain` and (for a manual
  request) `X-Manual-Exposure-Verified: true`, so callers can log what the
  sensor actually used.
- On the way back to the warm pipeline, **auto-exposure is switched back on
  explicitly**. The Pi IPA keeps AGC state across `configure()`, so without
  this a manual still leaves the warm `/` frames stuck at that exposure.
  The AGC restarts from the manual values, so the first warm frames after a
  still are transitional for a few hundred ms.
- `/health` does not wait for a full-res still: while one holds the camera,
  it reports the last-known lens position with `"lens": {..., "busy": true}`.

Before 2026-12-10 the override was set *after* `start()` with a 0.6 s
"settle", and the grabbed still was whatever frame came next. On the imx519
(rpi-hil003) that frame was always auto-exposed (EXIF 250 ms / ISO 600 for
200, 1500 and 100000 us requests alike), and the manual values then leaked
into the warm frames (1495 us / ISO 100, near-black). If a still's
`X-Exposure-Us` header is missing on the picamera2 backend, the host runs
pre-fix code: redeploy. (Backends without a native-res path, e.g. v4l2,
return the warm frame with no headers either.)

Tuned values (picked against the pre-fix server, so re-check them after the
fix is deployed):

| panel | sensor / bench | exposure / gain |
|---|---|---|
| 170x320 i8080 ST7789 TFT (LilyGo T-Display-S3) | imx708, lights off | `32000` / `3.0` (6000/1.0 came out near-black) |

**White balance is not a query knob.** The server applies no
`AwbEnable`/`ColourGains` override, so neutralise any colour cast in the
consumer (white-patch off the lit text); see the controller's
`capture_display` stage.

`?full=1` returns the **native** frame, which is 2x the warm `/` frame on both
bench sensors: 4656x3496 vs 2328x1748 on the imx519, 4608x2592 vs 2304x1296 on
the imx708. A ROI drawn on one must be scaled to the other by
`actual_dims / roi_frame_dims`.

## Architecture

Each backend opens the camera once at startup and runs a daemon grabber thread that writes the latest JPEG into a single-slot buffer. HTTP handlers serve from that buffer — no per-request camera open, no per-request AF cycle. AF runs continuously inside the camera's own pipeline (libcamera for Pi CSI, UVC controls for webcams), so snapshots stay sharp without explicit triggering.

The `/stream` endpoint avoids re-sending identical frames by waiting for a new timestamp before emitting the next multipart part.

## IMX519 autofocus footnote

The IMX519 is not auto-detected by `camera_auto_detect=1`: it needs `dtoverlay=imx519` in an `[all]` section of `config.txt` (`HIL_CAMERA_OVERLAY=imx519` adds it and runs this patch). Pi OS ships an `imx519.json` tuning file with no `rpi.af` algorithm block — but the libcamera IPA library does have the AF algorithm code compiled in. Symptom: `set_controls({"AfMode": Continuous})` emits `WARN IPARPI ipa_base.cpp: Could not set AF_MODE - no AF algorithm` and the lens never moves. `tuning/imx519-af-patch.py` adds an AF block (lens map `[0.0, 0, 32.0, 1023]`, matching the Arducam IMX519 16MP module) and continuous AF starts working immediately on next libcamera open. The patch is idempotent; the original tuning is saved as `imx519.json.preaf`.
