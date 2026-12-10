"""Manual exposure on the camera-server's picamera2 full-res still path.

Regression for matrix infra #11: ``GET /?full=1&exposure=..&gain=..`` stills of
a backlit 16x2 LCD came out white at every exposure, because the override was
set *after* ``start()`` and the grabbed frame was still auto-exposed (EXIF on
the bench: 250 ms / ISO 600 for 200, 1500 and 100000 us requests alike). The
manual values then landed on later frames and stuck to the warm pipeline
(warm frames at 1495 us / ISO 100, near-black).

The fake below models the two properties that caused it:

* controls given to ``set_controls`` after ``start()`` reach the sensor only a
  few frames later (``SET_CONTROLS_DELAY``), while controls in the
  configuration apply from the first frame;
* the AGC's manual/auto state belongs to the IPA, so it survives
  ``configure()`` until something switches AE back on.
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

CAMERA_SERVER_DIR = Path(__file__).resolve().parents[1] / "tools" / "camera-server"
sys.path.insert(0, str(CAMERA_SERVER_DIR))

from backends import picamera2_backend  # noqa: E402
from backends.base import FrameConfig, ManualExposureNotApplied  # noqa: E402
from backends.picamera2_backend import Picamera2Backend  # noqa: E402
from illuminators import NullIlluminator  # noqa: E402
from server import (  # noqa: E402
    MAX_EXPOSURE_US,
    SnapshotHandler,
    manual_controls_from_query,
)

SENSOR = (4656, 3496)
WARM = (2328, 1748)
# What auto-exposure picks on the dark bench (from the frames' EXIF).
AE_STILL = (249995, 6.0)
AE_VIDEO = (32844, 6.0)
SET_CONTROLS_DELAY = 3  # frames before a post-start set_controls takes effect


class _Enum:
    def __init__(self, **members):
        self.__dict__.update(members)


class _FakeControls:
    AfModeEnum = _Enum(Manual=0, Auto=1, Continuous=2)
    AfRangeEnum = _Enum(Normal=0, Macro=1, Full=2)
    AfSpeedEnum = _Enum(Normal=0, Fast=1)
    AfMeteringEnum = _Enum(Auto=0, Windows=1)
    ExposureTimeModeEnum = _Enum(Auto=0, Manual=1)
    AnalogueGainModeEnum = _Enum(Auto=0, Manual=1)


class _FakeRequest:
    def __init__(self, cam: FakePicamera2, metadata: dict):
        self._cam = cam
        self._md = metadata
        self.released = False

    def get_metadata(self) -> dict:
        return dict(self._md)

    def save(self, name: str, fileobj, format: str | None = None) -> None:  # noqa: A002
        assert name == "main"
        fileobj.write(b"\xff\xd8" + json.dumps(self._md).encode() + b"\xff\xd9")

    def release(self) -> None:
        self.released = True


class FakePicamera2:
    """Stateful stand-in for a Picamera2 handle on an imx519."""

    def __init__(
        self,
        *,
        libcamera_modes: bool = False,
        ae_wrapper: bool = False,
        ignore_manual: bool = False,
    ):
        self.sensor_resolution = SENSOR
        self.sensor_modes = [
            {"size": (1280, 720), "crop_limits": (1048, 1042, 2560, 1440)},
            {"size": WARM, "crop_limits": (0, 0, *SENSOR)},
            {"size": SENSOR, "crop_limits": (0, 0, *SENSOR)},
        ]
        self.camera_properties = {"ScalerCropMaximum": (0, 0, *SENSOR)}
        self.camera_controls = {
            "AfMode": (0, 2, 0),
            "AfMetering": (0, 1, 0),
            "LensPosition": (0.0, 32.0, 1.0),
            "ExposureTime": (100, 600_000_000, 20_000),
            "AnalogueGain": (1.0, 16.0, 1.0),
            "FrameDurationLimits": (100, 1_000_000_000, 33_333),
        }
        # libcamera >= 0.5 adds ExposureTimeMode / AnalogueGainMode. The Pi
        # build still advertises AeEnable as a wrapper over them
        # (ae_wrapper=True, the real 0.5 case); libcamera_modes alone models a
        # build that drops it.
        if libcamera_modes:
            self.camera_controls["ExposureTimeMode"] = (0, 1, 0)
            self.camera_controls["AnalogueGainMode"] = (0, 1, 0)
        if ae_wrapper or not libcamera_modes:
            self.camera_controls["AeEnable"] = (False, True, True)
        self.ignore_manual = ignore_manual
        self.options: dict = {}
        self.started = False
        self.config: dict | None = None
        self.frame = 0
        self.pending: list[tuple[int, dict]] = []
        self.sent_controls: list[dict] = []
        # IPA-owned AGC state: survives configure().
        self.manual = False
        self.fixed_exposure: int | None = None
        self.fixed_gain: float | None = None
        self.lens = 1.0

    # -- configuration ------------------------------------------------------
    def _cfg(self, use_case: str, main, raw, controls) -> dict:
        defaults = (
            {"FrameDurationLimits": (100, 1_000_000_000)}
            if use_case == "still"
            else {"FrameDurationLimits": (33333, 33333)}
        )
        return {
            "use_case": use_case,
            "main": main,
            "raw": raw,
            "controls": defaults | dict(controls or {}),
        }

    def create_still_configuration(self, main=None, raw=None, controls=None, **_kw):
        return self._cfg("still", main, raw, controls)

    def create_video_configuration(self, main=None, raw=None, controls=None, **_kw):
        return self._cfg("video", main, raw, controls)

    def configure(self, cfg: dict) -> None:
        assert not self.started, "configure() while running"
        self.config = cfg
        self.pending = []

    def start(self) -> None:
        assert self.config is not None
        self.started = True
        self.frame = 0
        self._apply(self.config["controls"])  # config controls: live from frame 0

    def stop(self) -> None:
        # Frames keep streaming until stop(): on the bench the old 0.6 s settle
        # let the late set_controls reach the IPA, whose state then outlived
        # configure() and stuck to the warm pipeline.
        if self.started:
            for _f, c in self.pending:
                self._apply(c)
            self.pending = []
        self.started = False

    def close(self) -> None:
        self.started = False

    # -- controls -----------------------------------------------------------
    def _check_advertised(self, ctrls: dict) -> None:
        for name in ctrls:
            if name not in self.camera_controls and name not in (
                "FrameDurationLimits",
                "NoiseReductionMode",
                "AfRange",
                "AfSpeed",
                "AfWindows",
            ):
                raise RuntimeError(f"Control {name} is not advertised by libcamera")

    def set_controls(self, ctrls: dict) -> None:
        self._check_advertised(ctrls)
        if self.started:
            self.pending.append((self.frame + SET_CONTROLS_DELAY, dict(ctrls)))
        else:
            self.config = dict(self.config or {})
            self.config["controls"] = dict(self.config.get("controls", {})) | dict(ctrls)

    def _apply(self, ctrls: dict) -> None:
        self._check_advertised(ctrls)
        self.sent_controls.append(dict(ctrls))
        if self.ignore_manual:
            return
        # The IPA handles the mode controls first; ExposureTime/AnalogueGain
        # are ignored while the matching mode is Auto.
        if "ExposureTimeMode" in ctrls:
            self.manual = ctrls["ExposureTimeMode"] == 1
        elif "AeEnable" in ctrls:
            self.manual = not ctrls["AeEnable"]
        if "ExposureTime" in ctrls:
            self.fixed_exposure = int(ctrls["ExposureTime"])
        if "AnalogueGain" in ctrls:
            self.fixed_gain = float(ctrls["AnalogueGain"])
        if "LensPosition" in ctrls:
            self.lens = float(ctrls["LensPosition"])

    # -- frames -------------------------------------------------------------
    def _next_metadata(self) -> dict:
        assert self.started, "capture on a stopped camera"
        self.frame += 1
        due = [c for f, c in self.pending if f <= self.frame]
        self.pending = [(f, c) for f, c in self.pending if f > self.frame]
        for c in due:
            self._apply(c)
        still = self.config["use_case"] == "still"
        if self.manual:
            exp = self.fixed_exposure - 5  # whole-line quantisation (1500 -> 1495)
            gain = self.fixed_gain
        else:
            exp, gain = AE_STILL if still else AE_VIDEO
        return {
            "ExposureTime": exp,
            "AnalogueGain": gain,
            "LensPosition": self.lens,
            "size": self.config["main"]["size"],
        }

    def capture_request(self) -> _FakeRequest:
        return _FakeRequest(self, self._next_metadata())

    def capture_metadata(self) -> dict:
        return self._next_metadata()

    def capture_file(self, fileobj, format: str = "jpeg") -> None:  # noqa: A002
        req = self.capture_request()
        req.save("main", fileobj, format=format)
        req.release()


def _decode(jpeg: bytes) -> dict:
    assert jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")
    md = json.loads(jpeg[2:-2])
    md["size"] = tuple(md["size"])
    return md


@pytest.fixture(autouse=True)
def _fake_libcamera(monkeypatch):
    monkeypatch.setattr(picamera2_backend, "controls", _FakeControls)
    # The old path slept 0.6 s to "settle"; frames here are instantaneous.
    monkeypatch.setattr(picamera2_backend.time, "sleep", lambda _s: None)


def _backend(cam: FakePicamera2) -> Picamera2Backend:
    backend = Picamera2Backend(FrameConfig(width=WARM[0], height=WARM[1], fps=5))
    cam.configure(cam.create_video_configuration(main={"size": WARM}, raw={"size": WARM}))
    cam.start()
    backend._cam = cam
    backend.manual_settle_timeout_s = 0.2
    return backend


MANUAL = {"AeEnable": False, "ExposureTime": 1500, "AnalogueGain": 1.0}


def test_full_still_is_exposed_at_the_requested_manual_values():
    cam = FakePicamera2()
    backend = _backend(cam)
    jpeg, info = backend.capture_full(MANUAL)
    md = _decode(jpeg)
    assert md["size"] == SENSOR
    assert md["ExposureTime"] == pytest.approx(1500, abs=10)
    assert md["AnalogueGain"] == pytest.approx(1.0)
    assert info == {"exposure_us": 1495, "analogue_gain": 1.0, "verified": True}


def test_capture_full_jpeg_keeps_its_signature_and_applies_the_override():
    cam = FakePicamera2()
    backend = _backend(cam)
    md = _decode(backend.capture_full_jpeg(controls_override=MANUAL))
    assert md["ExposureTime"] == pytest.approx(1500, abs=10)


def test_different_exposures_give_different_stills():
    """The bench symptom: 200 us and 100000 us stills were identical (both AE)."""
    cam = FakePicamera2()
    backend = _backend(cam)
    short = _decode(backend.capture_full_jpeg({**MANUAL, "ExposureTime": 200}))
    long = _decode(backend.capture_full_jpeg({**MANUAL, "ExposureTime": 100000}))
    assert short["ExposureTime"] < 1000
    assert long["ExposureTime"] > 90000


def test_manual_still_does_not_leak_into_the_warm_pipeline():
    cam = FakePicamera2()
    backend = _backend(cam)
    backend.capture_full_jpeg(MANUAL)
    assert cam.config["use_case"] == "video" and cam.started
    for _ in range(SET_CONTROLS_DELAY + 3):  # even after any late controls land
        warm = _decode(backend._grab_jpeg())
    assert (warm["ExposureTime"], warm["AnalogueGain"]) == AE_VIDEO
    assert warm["size"] == WARM


def test_auto_still_heals_a_manual_state_left_by_an_older_build():
    cam = FakePicamera2()
    backend = _backend(cam)
    cam.manual, cam.fixed_exposure, cam.fixed_gain = True, 1500, 1.0  # leaked state
    md = _decode(backend.capture_full_jpeg())
    assert (md["ExposureTime"], md["AnalogueGain"]) == AE_STILL
    warm = _decode(backend._grab_jpeg())
    assert (warm["ExposureTime"], warm["AnalogueGain"]) == AE_VIDEO


def test_libcamera_0_5_modes_are_used_instead_of_aeenable():
    cam = FakePicamera2(libcamera_modes=True)
    backend = _backend(cam)
    jpeg = backend.capture_full_jpeg(MANUAL)
    assert _decode(jpeg)["ExposureTime"] == pytest.approx(1500, abs=10)
    still_controls = next(c for c in cam.sent_controls if "ExposureTime" in c)
    assert still_controls["ExposureTimeMode"] == 1
    assert still_controls["AnalogueGainMode"] == 1
    assert "AeEnable" not in still_controls
    assert all("AeEnable" not in c for c in cam.sent_controls)
    warm = _decode(backend._grab_jpeg())
    assert (warm["ExposureTime"], warm["AnalogueGain"]) == AE_VIDEO


def test_libcamera_0_5_with_aeenable_wrapper_sends_both_consistently():
    """Real libcamera 0.5 on the Pi: AeEnable still advertised next to the modes."""
    cam = FakePicamera2(libcamera_modes=True, ae_wrapper=True)
    backend = _backend(cam)
    jpeg, info = backend.capture_full(MANUAL)
    assert _decode(jpeg)["ExposureTime"] == pytest.approx(1500, abs=10)
    assert info["verified"] is True
    still_controls = next(c for c in cam.sent_controls if "ExposureTime" in c)
    assert still_controls["ExposureTimeMode"] == 1
    assert still_controls["AnalogueGainMode"] == 1
    assert still_controls["AeEnable"] is False
    restore = cam.sent_controls[-1]
    assert restore["ExposureTimeMode"] == 0 and restore["AeEnable"] is True
    for _ in range(SET_CONTROLS_DELAY + 3):
        warm = _decode(backend._grab_jpeg())
    assert (warm["ExposureTime"], warm["AnalogueGain"]) == AE_VIDEO


def test_non_finite_metadata_or_request_never_verifies():
    nan, inf = float("nan"), float("inf")
    match = picamera2_backend._manual_matches
    assert match({"ExposureTime": 1495, "AnalogueGain": 1.0}, 1500, 1.0)
    assert not match({"ExposureTime": 1495, "AnalogueGain": nan}, 1500, 1.0)
    assert not match({"ExposureTime": 1495, "AnalogueGain": 1.0}, 1500, nan)
    assert not match({"ExposureTime": inf, "AnalogueGain": 1.0}, 1500, 1.0)


def test_get_lens_does_not_block_behind_a_held_camera():
    cam = FakePicamera2()
    backend = _backend(cam)
    first = backend.get_lens()
    assert first["busy"] is False and first["position"] == 1.0
    backend.lens_probe_lock_timeout_s = 0.05
    held, release = threading.Event(), threading.Event()

    def hold():
        with backend._cam_lock:
            held.set()
            release.wait(5)

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    held.wait(5)
    try:
        lens = backend.get_lens()
    finally:
        release.set()
        t.join(5)
    assert lens["busy"] is True
    assert lens["position"] == 1.0  # last known, not None
    assert backend.get_lens()["busy"] is False


def test_sensor_that_never_applies_manual_raises_and_restores_video():
    cam = FakePicamera2(ignore_manual=True)
    backend = _backend(cam)
    with pytest.raises(ManualExposureNotApplied, match="ExposureTime=1500"):
        backend.capture_full(MANUAL)
    # The warm pipeline is back up even though the still failed.
    assert cam.config["use_case"] == "video" and cam.started
    assert _decode(backend._grab_jpeg())["size"] == WARM


def test_exposure_is_clamped_to_the_advertised_range():
    cam = FakePicamera2()
    cam.camera_controls["ExposureTime"] = (500, 100_000, 20_000)
    backend = _backend(cam)
    jpeg, info = backend.capture_full({**MANUAL, "ExposureTime": 50})
    assert info["verified"] is True
    assert _decode(jpeg)["ExposureTime"] == pytest.approx(500, abs=10)


def test_long_exposure_is_not_clamped_to_the_video_mode_max():
    """A video-mode ExposureTime max must not silently shorten a still."""
    cam = FakePicamera2()
    cam.camera_controls["ExposureTime"] = (100, 33_333, 20_000)  # video-mode range
    backend = _backend(cam)
    jpeg, info = backend.capture_full({**MANUAL, "ExposureTime": 100_000})
    assert info["verified"] is True
    assert _decode(jpeg)["ExposureTime"] == pytest.approx(100_000, abs=10)


def test_lens_controls_are_reapplied_after_the_still():
    cam = FakePicamera2()
    backend = _backend(cam)
    backend.set_lens(mode="manual", position=19.9)
    backend.capture_full_jpeg(MANUAL)
    assert cam.config["controls"]["LensPosition"] == 19.9


# ---- HTTP layer ------------------------------------------------------------


def test_manual_controls_from_query():
    assert manual_controls_from_query({}) is None
    assert manual_controls_from_query({"gain": ["3"]}) is None
    assert manual_controls_from_query({"exposure": ["1500"]}) == {
        "AeEnable": False,
        "ExposureTime": 1500,
        "AnalogueGain": 1.0,
    }
    assert manual_controls_from_query({"exposure": ["32000.0"], "gain": ["3"]}) == {
        "AeEnable": False,
        "ExposureTime": 32000,
        "AnalogueGain": 3.0,
    }
    for bad in (
        {"exposure": ["fast"]},
        {"exposure": ["-5"]},
        {"exposure": ["10"], "gain": ["0"]},
        {"exposure": ["inf"]},
        {"exposure": ["1e400"]},
        {"exposure": ["nan"]},
        {"exposure": ["1500"], "gain": ["nan"]},
        {"exposure": ["1500"], "gain": ["inf"]},
        {"exposure": [str(MAX_EXPOSURE_US + 1)]},
        {"exposure": ["60000000"]},
    ):
        with pytest.raises(ValueError):
            manual_controls_from_query(bad)
    assert manual_controls_from_query({"exposure": [str(MAX_EXPOSURE_US)]})["ExposureTime"] == (
        MAX_EXPOSURE_US
    )


@pytest.fixture
def picam_server():
    cam = FakePicamera2()
    backend = _backend(cam)
    server = ThreadingHTTPServer(("127.0.0.1", 0), SnapshotHandler)
    server.backend = backend
    server.illuminator = NullIlluminator()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], cam
    finally:
        server.shutdown()
        server.server_close()


def test_http_full_manual_reports_applied_exposure(picam_server):
    port, _cam = picam_server
    url = f"http://127.0.0.1:{port}/?full=1&exposure=1500&gain=1.0"
    with urllib.request.urlopen(url, timeout=5) as r:
        body = r.read()
        assert r.headers["X-Exposure-Us"] == "1495"
        assert r.headers["X-Analogue-Gain"] == "1.000"
        assert r.headers["X-Manual-Exposure-Verified"] == "true"
    assert _decode(body)["ExposureTime"] == 1495


def test_http_full_manual_not_applied_is_503(picam_server):
    port, cam = picam_server
    cam.ignore_manual = True
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/?full=1&exposure=1500", timeout=5)
    assert exc.value.code == 503


def test_http_full_bad_exposure_is_400(picam_server):
    port, _cam = picam_server
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/?full=1&exposure=abc", timeout=5)
    assert exc.value.code == 400


@pytest.mark.parametrize(
    "query", ["exposure=inf", "exposure=1e400", "exposure=1500&gain=nan", "exposure=60000000"]
)
def test_http_full_out_of_range_or_non_finite_is_400(picam_server, query):
    port, cam = picam_server
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/?full=1&{query}", timeout=5)
    assert exc.value.code == 400
    assert cam.config["use_case"] == "video"  # the camera was never touched


def test_http_full_auto_has_no_verified_header(picam_server):
    port, _cam = picam_server
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/?full=1", timeout=5) as r:
        r.read()
        assert r.headers["X-Exposure-Us"] == str(AE_STILL[0])
        assert r.headers.get("X-Manual-Exposure-Verified") is None
