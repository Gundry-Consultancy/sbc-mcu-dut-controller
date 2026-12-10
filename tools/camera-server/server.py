#!/usr/bin/env python3
"""HTTP server: snapshots, MJPEG stream, lens + illuminator control.

Endpoints:
    GET  /            -> image/jpeg (latest frame from the warm pipeline)
    GET  /?full=1     -> image/jpeg at sensor-native resolution (slow ~1-2s);
                         &exposure=<us>&gain=<x> pins manual exposure/gain for
                         that one still (self-lit panels that auto-exposure
                         blows out or crushes); exposure must be finite and
                         <= 2 s (MAX_EXPOSURE_US), else 400. The frame is verified against
                         its metadata (503 if the sensor never applied it);
                         X-Exposure-Us / X-Analogue-Gain report what was used.
    GET  /stream      -> multipart/x-mixed-replace MJPEG stream
    GET  /health      -> JSON: backend, AF, lens state, illuminator state
    POST /lens        -> JSON body {"mode": "auto"|"manual", "position": float}
    POST /illuminator -> JSON body {"brightness": int 0..255}
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

# Allow running as a script (python3 server.py) without installing as a package.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from backends import Backend, BackendUnavailable, autodetect, load_backend
    from backends.base import FrameConfig
    from illuminators import Illuminator, NullIlluminator, build_illuminator
else:
    from .backends import Backend, BackendUnavailable, autodetect, load_backend
    from .backends.base import FrameConfig
    from .illuminators import Illuminator, NullIlluminator, build_illuminator


MJPEG_BOUNDARY = "hilcamframe"


class SnapshotHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/")
        query = parse_qs(parts.query)
        if path in ("", "/"):
            if query.get("full", ["0"])[0] in ("1", "true", "yes"):
                self._serve_snapshot_full(query)
            else:
                self._serve_snapshot()
        elif path == "/health":
            self._serve_health()
        elif path == "/stream":
            self._serve_stream()
        else:
            self.send_error(404, "not found")

    def do_POST(self) -> None:
        path = urlsplit(self.path).path.rstrip("/")
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError as exc:
            self.send_error(400, f"invalid JSON: {exc}")
            return
        if path == "/lens":
            self._handle_lens(body)
        elif path == "/illuminator":
            self._handle_illuminator(body)
        else:
            self.send_error(404, "not found")

    # ---- GET handlers ----

    def _serve_snapshot(self) -> None:
        try:
            jpeg = self.server.backend.read_jpeg()  # type: ignore[attr-defined]
        except TimeoutError as exc:
            self.send_error(503, str(exc))
            return
        self._send_jpeg(jpeg)

    def _serve_snapshot_full(self, query: dict | None = None) -> None:
        backend: Backend = self.server.backend  # type: ignore[attr-defined]
        try:
            co = manual_controls_from_query(query or {})
        except ValueError as exc:
            self.send_error(400, str(exc))
            return
        try:
            jpeg, info = backend.capture_full(controls_override=co)
        except NotImplementedError:
            # Backend can't do native-res; fall back to the warm pipeline frame.
            jpeg, info = backend.read_jpeg(), {}
        except Exception as exc:  # noqa: BLE001
            # Includes ManualExposureNotApplied: a frame at the wrong exposure
            # is worse than no frame (a white/black "proof" looks like a DUT bug).
            self.send_error(503, f"full-res capture failed: {exc}")
            return
        self._send_jpeg(jpeg, capture_headers(info))

    def _send_jpeg(self, jpeg: bytes, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(jpeg)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(jpeg)

    def _serve_health(self) -> None:
        backend: Backend = self.server.backend  # type: ignore[attr-defined]
        illuminator: Illuminator = self.server.illuminator  # type: ignore[attr-defined]
        body = json.dumps(
            {
                "ok": True,
                "backend": backend.name,
                "autofocus": backend.supports_autofocus(),
                "width": backend.cfg.width,
                "height": backend.cfg.height,
                "fps": backend.cfg.fps,
                "lens": backend.get_lens(),
                "illuminator": illuminator_state(illuminator),
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_stream(self) -> None:
        backend: Backend = self.server.backend  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header(
            "Content-Type",
            f"multipart/x-mixed-replace; boundary={MJPEG_BOUNDARY}",
        )
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last_ts = 0.0
        try:
            while True:
                # Re-read until we get a frame newer than the one we last sent
                # so /stream doesn't burn CPU repeating identical bytes.
                for _ in range(50):
                    with backend._lock:  # noqa: SLF001 — internal coupling is intentional
                        ts = backend._latest_ts  # noqa: SLF001
                        jpeg = backend._latest  # noqa: SLF001
                    if jpeg is not None and ts != last_ts:
                        break
                    time.sleep(0.02)
                else:
                    continue
                last_ts = ts
                part = (
                    f"--{MJPEG_BOUNDARY}\r\n"
                    f"Content-Type: image/jpeg\r\n"
                    f"Content-Length: {len(jpeg)}\r\n\r\n"
                ).encode()
                self.wfile.write(part)
                self.wfile.write(jpeg)
                self.wfile.write(b"\r\n")
        except (BrokenPipeError, ConnectionResetError):
            return

    # ---- POST handlers ----

    def _handle_lens(self, body: dict) -> None:
        backend: Backend = self.server.backend  # type: ignore[attr-defined]
        mode = body.get("mode", "auto")
        position = body.get("position")
        window = body.get("window")
        if isinstance(window, dict):
            try:
                window = (window["x"], window["y"], window["w"], window["h"])
            except (KeyError, TypeError):
                self.send_error(400, "window must have x, y, w, h")
                return
        try:
            backend.set_lens(mode=mode, position=position, window=window)
        except NotImplementedError as exc:
            self.send_error(501, str(exc))
            return
        except ValueError as exc:
            self.send_error(400, str(exc))
            return
        self._send_json({"ok": True, "lens": backend.get_lens()})

    def _handle_illuminator(self, body: dict) -> None:
        illuminator: Illuminator = self.server.illuminator  # type: ignore[attr-defined]
        try:
            brightness = int(body.get("brightness", 0))
        except (TypeError, ValueError) as exc:
            self.send_error(400, f"brightness must be int: {exc}")
            return
        illuminator.set_brightness(brightness)
        self._send_json({"ok": True, "illuminator": illuminator_state(illuminator)})

    def _send_json(self, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:
        if self.path == "/health":
            return
        print(f"{self.address_string()} - {fmt % args}", flush=True)


# Longest manual exposure a full-res still may ask for. The capture holds the
# camera lock for roughly 4 frames of it (plus two reconfigures), stopping the
# warm pipeline and lens probes meanwhile, and the controller's capture_display
# gives up after 40 s; a longer request is a typo, not a bench setting.
MAX_EXPOSURE_US = 2_000_000


def manual_controls_from_query(query: dict) -> dict | None:
    """``?exposure=<us>&gain=<x>`` -> a manual-exposure override, or None for AE.

    ``gain`` defaults to 1.0 when only ``exposure`` is given; ``gain`` alone is
    ignored (the server has never offered gain-only, keep it that way). Raises
    ValueError (-> HTTP 400) for a non-numeric, non-finite or non-positive
    value, or an exposure above ``MAX_EXPOSURE_US``.
    """
    exp = (query.get("exposure") or [None])[0]
    if not exp:
        return None
    gain = (query.get("gain") or ["1.0"])[0] or "1.0"
    try:
        exposure_f = float(exp)
        analogue_gain = float(gain)
    except ValueError:
        raise ValueError(f"exposure/gain must be numbers, got exposure={exp!r} gain={gain!r}")
    if not (math.isfinite(exposure_f) and math.isfinite(analogue_gain)):
        raise ValueError(f"exposure/gain must be finite, got exposure={exp!r} gain={gain!r}")
    exposure_us = int(exposure_f)
    if exposure_us <= 0 or analogue_gain <= 0:
        raise ValueError("exposure and gain must be positive")
    if exposure_us > MAX_EXPOSURE_US:
        raise ValueError(
            f"exposure {exposure_us} us is above the {MAX_EXPOSURE_US} us limit"
        )
    return {"AeEnable": False, "ExposureTime": exposure_us, "AnalogueGain": analogue_gain}


def capture_headers(info: dict) -> dict[str, str]:
    """Response headers reporting what the sensor applied to a full-res still."""
    headers: dict[str, str] = {}
    if info.get("exposure_us") is not None:
        headers["X-Exposure-Us"] = str(int(info["exposure_us"]))
    if info.get("analogue_gain") is not None:
        headers["X-Analogue-Gain"] = f"{float(info['analogue_gain']):.3f}"
    if info.get("verified") is not None:
        headers["X-Manual-Exposure-Verified"] = "true" if info["verified"] else "false"
    return headers


def build_backend(args) -> Backend:
    cfg = FrameConfig(
        width=args.width,
        height=args.height,
        fps=args.fps,
        jpeg_quality=args.jpeg_quality,
    )
    kwargs: dict = {}
    if args.device:
        kwargs["device"] = args.device
    if args.camera_num is not None:
        kwargs["camera_num"] = args.camera_num

    if args.backend == "auto":
        return autodetect(cfg, **{k: v for k, v in kwargs.items() if k != "device"})
    if args.backend == "picamera2":
        return load_backend("picamera2", cfg, camera_num=args.camera_num or 0)
    if args.backend == "v4l2":
        return load_backend("v4l2", cfg, device=args.device or "/dev/video0")
    raise BackendUnavailable(f"unknown backend: {args.backend}")


def illuminator_state(illuminator: Illuminator) -> dict:
    """The illuminator block reported by /health and POST /illuminator."""
    return {
        "kind": illuminator.kind,
        "available": illuminator.is_available(),
        "brightness": illuminator.get_brightness(),
        "max_brightness": illuminator.max_brightness,
    }


def _brightness_arg(value: str) -> int:
    v = int(value)
    if not 0 <= v <= 255:
        raise argparse.ArgumentTypeError(f"max brightness must be 0..255, got {v}")
    return v


def build_illuminator_from_args(args) -> Illuminator:
    if args.no_neopixel:
        illuminator: Illuminator = NullIlluminator()
    else:
        illuminator = build_illuminator(
            kind="neopixel", pin=args.neopixel_pin, count=args.neopixel_count
        )
    illuminator.max_brightness = args.max_brightness
    return illuminator


def main() -> None:
    ap = argparse.ArgumentParser(description="HIL camera snapshot server")
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument(
        "--backend",
        choices=("auto", "picamera2", "v4l2"),
        default="auto",
    )
    ap.add_argument("--device", default=None, help="V4L2 device path (v4l2 backend)")
    ap.add_argument(
        "--camera-num", type=int, default=None, help="libcamera camera index (picamera2)"
    )
    # 0 means "use sensor native resolution" — backend-resolved at open
    # time. Raw stream stays pinned to full sensor so FoV is preserved
    # even when main is downscaled.
    ap.add_argument("--width", type=int, default=0)
    ap.add_argument("--height", type=int, default=0)
    ap.add_argument("--fps", type=int, default=5)
    ap.add_argument("--jpeg-quality", type=int, default=85)
    # Illuminator: NeoPixel attached on Adafruit STEMMA 3-pin (default D18,
    # 32 pixels). Override per-host or set --no-neopixel to disable.
    ap.add_argument(
        "--neopixel-pin",
        default="D18",
        help=(
            "Blinka board pin for NeoPixel data line (default D18). "
            "rpi_ws281x only supports D12, D13, D18, D19, D21, D10 — "
            "bridge the ring there if your STEMMA connector lands elsewhere."
        ),
    )
    ap.add_argument("--neopixel-count", type=int, default=32)
    ap.add_argument(
        "--max-brightness",
        type=_brightness_arg,
        default=_brightness_arg(os.environ.get("HIL_NEOPIXEL_MAX_BRIGHTNESS", "255")),
        help=(
            "ceiling (0..255) every illuminator request is clamped to, e.g. 102 = 40%% "
            "(default $HIL_NEOPIXEL_MAX_BRIGHTNESS or 255)"
        ),
    )
    ap.add_argument(
        "--no-neopixel",
        action="store_true",
        help="disable illuminator entirely (force NullIlluminator)",
    )
    args = ap.parse_args()

    try:
        backend = build_backend(args)
    except BackendUnavailable as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)

    illuminator = build_illuminator_from_args(args)
    backend.start()

    server = ThreadingHTTPServer((args.bind, args.port), SnapshotHandler)
    server.backend = backend  # type: ignore[attr-defined]
    server.illuminator = illuminator  # type: ignore[attr-defined]
    print(
        f"HIL snapshot server: backend={backend.name} "
        f"af={backend.supports_autofocus()} "
        f"resolution={backend.cfg.width}x{backend.cfg.height}@{backend.cfg.fps} "
        f"illuminator={illuminator.kind}({'on' if illuminator.is_available() else 'off'}) "
        f"listening on {args.bind}:{args.port}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        backend.stop()
        illuminator.close()


if __name__ == "__main__":
    main()
