"""Picamera2 backend (libcamera-based; Pi CSI and many libcamera boards).

Continuous AF runs on the camera's own pipeline so snapshots stay sharp
without per-request AF cycles.
"""
from __future__ import annotations

import io
import math
import threading
import time

from .base import Backend, BackendUnavailable, FrameConfig, ManualExposureNotApplied

try:
    from libcamera import controls  # type: ignore[import-not-found]
    from picamera2 import Picamera2  # type: ignore[import-not-found]
    _IMPORT_ERROR: Exception | None = None
except Exception as exc:  # noqa: BLE001
    Picamera2 = None  # type: ignore[assignment]
    controls = None  # type: ignore[assignment]
    _IMPORT_ERROR = exc


def _smallest_full_fov_mode(cam, sensor_size: tuple[int, int]) -> tuple[int, int]:
    """Pick the smallest sensor mode whose crop covers the full active area.

    Sensors typically expose multiple modes: smaller ones use a centre
    crop of the pixel array, larger ones use the full area (often via
    binning). We want the smallest *full-area* mode so FoV stays full
    while memory pressure stays manageable on small boards.
    """
    full_w, full_h = sensor_size
    candidates: list[tuple[int, int]] = []
    for mode in getattr(cam, "sensor_modes", []) or []:
        size = mode.get("size")
        crop = mode.get("crop_limits")
        if not size or not crop:
            continue
        _, _, cw, ch = crop
        # Mode is full-FoV when its crop window matches the active area.
        if cw >= full_w and ch >= full_h:
            candidates.append(size)
    if not candidates:
        return sensor_size
    return min(candidates, key=lambda s: s[0] * s[1])


# Manual-exposure verification: the sensor quantises exposure to whole lines
# (imx519: 1500 us -> 1495 us) and gain to register steps, so accept a match
# within 10% (or 100 us / 0.1x for tiny values).
_EXPOSURE_REL_TOL = 0.10
_EXPOSURE_ABS_TOL_US = 100
_GAIN_REL_TOL = 0.10
_GAIN_ABS_TOL = 0.1


def _enum_value(enum_name: str, member: str, fallback: int):
    """``controls.<enum_name>.<member>`` when libcamera has it, else ``fallback``."""
    enum = getattr(controls, enum_name, None) if controls is not None else None
    return getattr(enum, member, fallback) if enum is not None else fallback


def _exposure_controls(camera_controls, override: dict | None) -> dict:
    """Translate a ``capture_full`` override into the controls this libcamera takes.

    ``override`` is ``{"AeEnable": False, "ExposureTime": us, "AnalogueGain": x}``
    (``AeEnable`` optional; ``ExposureTime``/``AnalogueGain`` imply manual), or
    ``None`` for auto exposure. libcamera >= 0.5 replaced ``AeEnable`` with
    ``ExposureTimeMode`` / ``AnalogueGainMode``; use those when advertised so the
    fixed values aren't ignored, and only send ``AeEnable`` where it exists.

    Auto exposure is always spelled out (rather than just omitting the manual
    keys) because the Pi IPA keeps AGC state across ``configure()``: a manual
    exposure left behind by the previous still would otherwise stick to the
    warm pipeline and every later still.
    """
    override = dict(override or {})
    ae_requested = override.pop("AeEnable", None)
    manual = bool(override.get("ExposureTime") or override.get("AnalogueGain"))
    if ae_requested is False:
        manual = True
    has_modes = "ExposureTimeMode" in camera_controls
    out: dict = {}
    if manual:
        if has_modes:
            out["ExposureTimeMode"] = _enum_value("ExposureTimeModeEnum", "Manual", 1)
            if "AnalogueGainMode" in camera_controls:
                out["AnalogueGainMode"] = _enum_value("AnalogueGainModeEnum", "Manual", 1)
        if "AeEnable" in camera_controls or not has_modes:
            out["AeEnable"] = False
        out.update(override)
    else:
        if has_modes:
            out["ExposureTimeMode"] = _enum_value("ExposureTimeModeEnum", "Auto", 0)
            if "AnalogueGainMode" in camera_controls:
                out["AnalogueGainMode"] = _enum_value("AnalogueGainModeEnum", "Auto", 0)
        if "AeEnable" in camera_controls or not has_modes:
            out["AeEnable"] = True
    return out


def _clamp_to_range(camera_controls, name: str, value, *, upper: bool = True):
    """Clamp ``value`` to the (min, max, default) range libcamera advertises.

    ``upper=False`` skips the max: ``camera_controls`` is read while the video
    mode is configured, and its ExposureTime max can be the video frame
    duration rather than the still mode's. Clamping a long still exposure to
    it would pass verification against the wrong value; leave it unclamped
    and let the metadata check reject it (503) if the sensor can't do it.
    """
    rng = camera_controls.get(name) if hasattr(camera_controls, "get") else None
    try:
        lo, hi = rng[0], rng[1]
        if lo is not None and value < lo:
            return lo
        if upper and hi is not None and hi > 0 and value > hi:
            return hi
    except (TypeError, IndexError, KeyError):
        pass
    return value


def _manual_matches(md: dict, want_exp: int | None, want_gain: float | None) -> bool:
    """True when frame metadata ``md`` was exposed at the requested values.

    A non-finite request or metadata value never matches (NaN compares false
    against any tolerance, which would otherwise read as a match).
    """
    for v in (want_exp, want_gain):
        if v is not None and not math.isfinite(v):
            return False
    if want_exp:
        got = md.get("ExposureTime")
        if got is None or not math.isfinite(got):
            return False
        if abs(got - want_exp) > max(_EXPOSURE_REL_TOL * want_exp, _EXPOSURE_ABS_TOL_US):
            return False
    if want_gain:
        got = md.get("AnalogueGain")
        if got is None or not math.isfinite(got):
            return False
        if abs(got - want_gain) > max(_GAIN_REL_TOL * want_gain, _GAIN_ABS_TOL):
            return False
    return True


class Picamera2Backend(Backend):
    name = "picamera2"

    def __init__(self, cfg: FrameConfig, *, camera_num: int = 0):
        super().__init__(cfg)
        self._camera_num = camera_num
        self._cam = None
        self._lens_mode = "auto"
        self._manual_position: float | None = None
        # Normalized [0..1] AF window (region metering) and its last-resolved
        # sensor-pixel rectangle. None when metering full-frame.
        self._af_window_norm: tuple[float, float, float, float] | None = None
        self._af_window: tuple[int, int, int, int] | None = None
        # Serialises every call into the Picamera2 handle. The grabber thread
        # runs _grab_jpeg without the base frame lock, so without this it can
        # call capture_file while capture_full has the pipeline stopped or in
        # still mode (and steal the still's frames).
        self._cam_lock = threading.RLock()
        # Upper bound on how long capture_full waits for a frame that carries
        # the requested manual exposure before giving up (seconds, on top of a
        # per-frame allowance for the exposure itself).
        self.manual_settle_timeout_s = 4.0
        # /health must not stall behind a full-res still (seconds of lock
        # hold): get_lens waits this long, then reports the last-known
        # LensPosition with busy=True. Long enough to outlast a warm grab
        # (the grabber re-takes the lock every frame and RLock isn't fair; a
        # full-size JPEG encode on a Pi Zero 2W can take a few hundred ms),
        # short of the controller's 3 s probe timeout.
        self.lens_probe_lock_timeout_s = 1.0
        self._last_lens_position: float | None = None

    def supports_autofocus(self) -> bool:
        return True

    def set_lens(
        self,
        *,
        mode: str,
        position: float | None = None,
        window: tuple[float, float, float, float] | None = None,
    ) -> None:
        if self._cam is None:
            raise RuntimeError("camera not open")
        if mode == "auto":
            self._lens_mode = "auto"
            self._manual_position = None
            self._af_window_norm = None
            self._af_window = None
        elif mode == "manual":
            if position is None:
                raise ValueError("manual lens mode requires position")
            self._lens_mode = "manual"
            self._manual_position = float(position)
            self._af_window_norm = None
            self._af_window = None
        elif mode == "window":
            if window is None:
                raise ValueError("window lens mode requires window")
            self._lens_mode = "window"
            self._manual_position = None
            self._af_window_norm = tuple(float(v) for v in window)
        else:
            raise ValueError(f"unknown lens mode: {mode!r}")
        with self._cam_lock:
            self._cam.set_controls(self._lens_control_block())

    def _af_window_rect(
        self, norm: tuple[float, float, float, float]
    ) -> tuple[int, int, int, int]:
        """Map a normalized [0..1] rect to sensor pixels (AfWindows space).

        libcamera ``AfWindows`` are expressed in the coordinate system given by
        the ``ScalerCropMaximum`` property (the full active sensor area). Fall
        back to the max ``ScalerCrop`` range, then the sensor resolution, if the
        property isn't populated yet.
        """
        nx, ny, nw, nh = norm
        base = None
        try:
            base = self._cam.camera_properties.get("ScalerCropMaximum")
        except Exception:
            base = None
        if not base or len(base) != 4 or base[2] == 0 or base[3] == 0:
            try:
                base = self._cam.camera_controls["ScalerCrop"][1]  # max crop
            except Exception:
                base = None
        if not base or len(base) != 4 or base[2] == 0 or base[3] == 0:
            sw, sh = self._cam.sensor_resolution
            base = (0, 0, sw, sh)
        bx, by, bw, bh = base
        ix = int(bx + nx * bw)
        iy = int(by + ny * bh)
        iw = max(1, int(nw * bw))
        ih = max(1, int(nh * bh))
        return ix, iy, iw, ih

    def _lens_control_block(self) -> dict:
        """libcamera controls for the current lens mode.

        Resolves the AF window lazily (its sensor-pixel coords depend on the
        live sensor geometry) and degrades to full-frame continuous AF when the
        sensor lacks the ``AfMetering`` control.
        """
        if self._lens_mode == "manual" and self._manual_position is not None:
            self._af_window = None
            return {
                "AfMode": controls.AfModeEnum.Manual,
                "LensPosition": self._manual_position,
            }
        block = {
            "AfMode": controls.AfModeEnum.Continuous,
            "AfRange": controls.AfRangeEnum.Full,
            "AfSpeed": controls.AfSpeedEnum.Fast,
        }
        metering = getattr(controls, "AfMeteringEnum", None)
        can_window = metering is not None and "AfMetering" in self._cam.camera_controls
        if self._lens_mode == "window" and self._af_window_norm is not None and can_window:
            rect = self._af_window_rect(self._af_window_norm)
            self._af_window = rect
            block["AfMetering"] = metering.Windows
            block["AfWindows"] = [rect]
        else:
            # full-frame: explicitly reset metering when the sensor supports it
            self._af_window = None
            if can_window:
                block["AfMetering"] = metering.Auto
        return block

    def get_lens(self) -> dict:
        reported: float | None = None
        busy = False
        if self._cam is not None:
            if self._cam_lock.acquire(timeout=self.lens_probe_lock_timeout_s):
                try:
                    md = self._cam.capture_metadata()
                    reported = md.get("LensPosition")
                    self._last_lens_position = reported
                except Exception:
                    reported = None
                finally:
                    self._cam_lock.release()
            else:
                # A full-res still holds the camera; don't make the health
                # probe (3 s timeout on the controller) wait for it.
                busy = True
                reported = self._last_lens_position
        return {
            "mode": getattr(self, "_lens_mode", "auto"),
            "position": reported,
            "busy": busy,
            "manual_position": getattr(self, "_manual_position", None),
            "window": getattr(self, "_af_window_norm", None),
            "af_window_px": getattr(self, "_af_window", None),
        }

    def _open(self) -> None:
        if Picamera2 is None:
            raise BackendUnavailable(f"picamera2 not importable: {_IMPORT_ERROR}")
        try:
            cam = Picamera2(camera_num=self._camera_num)
            # Pin the raw stream to the sensor's native resolution so
            # libcamera selects a full-FoV sensor mode regardless of the
            # main stream size. Smaller raw modes on the IMX519 are
            # cropped centre reads — at 1280x720 you only see the middle
            # ~55% x 41% of the active area.
            sensor_size = cam.sensor_resolution
            full_fov_raw = _smallest_full_fov_mode(cam, sensor_size)
            # Resolve "native" (0) to the full-FoV raw mode picked above —
            # not the sensor's max resolution, because at 4656x3496 a
            # continuous video pipeline blows the Pi Zero 2W's CMA budget
            # (RGB main + raw stream + ISP buffers ~ 150-200MB).
            main_w = self.cfg.width or full_fov_raw[0]
            main_h = self.cfg.height or full_fov_raw[1]
            # video_configuration keeps the ISP+AF loop running at a stable
            # framerate, which is what continuous AF needs to converge. The
            # still_configuration runs the pipeline only during capture and
            # leaves AF starved.
            config = cam.create_video_configuration(
                main={"size": (main_w, main_h), "format": "RGB888"},
                raw={"size": full_fov_raw},
            )
            cam.configure(config)
            # Remember the resolved size so /health reports the actual stream.
            self.cfg.width = main_w
            self.cfg.height = main_h

            # Set AF controls before start() so they're active from frame 0.
            # Best-effort: sensors without an AF motor (CM2, CM HQ) lack the
            # AfMode control and would raise here.
            if "AfMode" in cam.camera_controls:
                cam.set_controls(
                    {
                        "AfMode": controls.AfModeEnum.Continuous,
                        "AfRange": controls.AfRangeEnum.Full,
                        "AfSpeed": controls.AfSpeedEnum.Fast,
                    }
                )

            cam.start()
            self._cam = cam
        except BackendUnavailable:
            raise
        except Exception as exc:
            raise BackendUnavailable(f"picamera2 open failed: {exc}") from exc

    def capture_full_jpeg(self, controls_override: dict | None = None) -> bytes:
        """Sensor-native still; see :meth:`capture_full`."""
        return self.capture_full(controls_override)[0]

    def capture_full(self, controls_override: dict | None = None) -> tuple[bytes, dict]:
        """Reconfigure to sensor-native still mode, capture, restore video.

        Costs ~1-2s per call (two reconfigures). ``controls_override`` (e.g.
        ``{"AeEnable": False, "ExposureTime": us, "AnalogueGain": x}``) pins a
        manual exposure for the still: needed for self-lit panels that
        auto-exposure blows out (backlit LCD) or crushes (TFT on a dark bench).

        The override goes into the still *configuration*, so libcamera applies
        it from the first frame at ``start()``. Frames are then checked against
        their metadata and discarded until one carries the requested exposure;
        if none does within the timeout, :class:`ManualExposureNotApplied` is
        raised rather than returning an auto-exposed frame. (The old path called
        ``set_controls`` after ``start()``, slept 0.6 s and grabbed whatever frame
        was next: on an imx519 the AE still runs ~250 ms frames, so the grab was
        always auto-exposed and the manual values only landed afterwards, where
        they leaked into the warm pipeline.)

        Returns ``(jpeg, info)``; ``info`` has the applied ``exposure_us`` /
        ``analogue_gain`` from the frame metadata and ``verified`` (``True`` when
        a manual override was confirmed, ``None`` for an auto-exposed still).
        """
        if self._cam is None:
            raise RuntimeError("camera not open")
        cam = self._cam
        with self._cam_lock:
            sensor_size = cam.sensor_resolution
            camera_controls = cam.camera_controls
            override = dict(controls_override or {})
            want_exp = override.get("ExposureTime")
            want_gain = override.get("AnalogueGain")
            if want_exp is not None:
                want_exp = int(
                    _clamp_to_range(camera_controls, "ExposureTime", int(want_exp), upper=False)
                )
                override["ExposureTime"] = want_exp
            if want_gain is not None:
                want_gain = float(
                    _clamp_to_range(camera_controls, "AnalogueGain", float(want_gain))
                )
                override["AnalogueGain"] = want_gain
            manual = bool(want_exp or want_gain)
            still_controls = _exposure_controls(camera_controls, override if manual else None)
            cam.stop()
            try:
                still_cfg = cam.create_still_configuration(
                    main={"size": sensor_size, "format": "RGB888"},
                    raw={"size": sensor_size},
                    controls=still_controls,
                )
                cam.configure(still_cfg)
                cam.start()
                cam.options["quality"] = self.cfg.jpeg_quality
                jpeg, md = self._grab_verified(cam, manual, want_exp, want_gain)
            finally:
                # Always restore the video pipeline, even on failure, so
                # subsequent / requests don't hang on a stopped camera. AE is
                # switched back on explicitly: the IPA keeps a manual exposure
                # across configure(), which left the warm frames near-black.
                cam.stop()
                video_cfg = cam.create_video_configuration(
                    main={
                        "size": (self.cfg.width, self.cfg.height),
                        "format": "RGB888",
                    },
                    raw={"size": _smallest_full_fov_mode(cam, sensor_size)},
                    controls=_exposure_controls(camera_controls, None),
                )
                cam.configure(video_cfg)
                # Re-apply AF / lens controls (incl. any AF window) before start
                # so they're live from frame 0.
                if "AfMode" in camera_controls:
                    cam.set_controls(self._lens_control_block())
                cam.start()
        if md.get("LensPosition") is not None:
            self._last_lens_position = md.get("LensPosition")
        info = {
            "exposure_us": md.get("ExposureTime"),
            "analogue_gain": md.get("AnalogueGain"),
            "verified": True if manual else None,
        }
        return jpeg, info

    def _grab_verified(
        self, cam, manual: bool, want_exp: int | None, want_gain: float | None
    ) -> tuple[bytes, dict]:
        """Grab one still; for a manual override, only one exposed as asked."""
        exp_s = (want_exp or 0) / 1e6
        deadline = time.monotonic() + self.manual_settle_timeout_s + 4 * exp_s
        last_md: dict = {}
        while True:
            request = cam.capture_request()
            try:
                md = dict(request.get_metadata() or {})
                if not manual or _manual_matches(md, want_exp, want_gain):
                    buf = io.BytesIO()
                    request.save("main", buf, format="jpeg")
                    return buf.getvalue(), md
                last_md = md
            finally:
                request.release()
            if time.monotonic() >= deadline:
                raise ManualExposureNotApplied(
                    "manual exposure not applied by the sensor: requested "
                    f"ExposureTime={want_exp} AnalogueGain={want_gain}, last frame had "
                    f"ExposureTime={last_md.get('ExposureTime')} "
                    f"AnalogueGain={last_md.get('AnalogueGain')}"
                )

    def _grab_jpeg(self) -> bytes:
        assert self._cam is not None
        buf = io.BytesIO()
        # capture_file with format="jpeg" uses the hardware ISP path when
        # available and respects JPEG quality via the global config.
        with self._cam_lock:
            self._cam.options["quality"] = self.cfg.jpeg_quality
            self._cam.capture_file(buf, format="jpeg")
        return buf.getvalue()

    def _close(self) -> None:
        if self._cam is not None:
            try:
                self._cam.stop()
                self._cam.close()
            finally:
                self._cam = None


BACKEND_CLASS = Picamera2Backend
