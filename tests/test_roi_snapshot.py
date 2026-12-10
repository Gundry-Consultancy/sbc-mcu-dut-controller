"""Unit tests for the frame-relative ROI snapshot helpers (pure, no IO)."""

from __future__ import annotations

import pytest

from hil_controller.adapters.camera import roi_snapshot

# ---------------------------------------------------------------------------
# full_res_url
# ---------------------------------------------------------------------------


def test_full_res_url_pi_camera_server():
    # Warm endpoint ending in "/" -> sensor-native still via ?full=1
    assert (
        roi_snapshot.full_res_url("http://192.168.1.234:8080/", [])
        == "http://192.168.1.234:8080/?full=1"
    )


def test_full_res_url_ip_webcam():
    # Android IP Webcam live snapshot -> full-res still
    assert (
        roi_snapshot.full_res_url("http://192.168.1.249:8080/shot.jpg", [])
        == "http://192.168.1.249:8080/photo.jpg"
    )


def test_full_res_url_explicit_stream_override():
    streams = [
        {"url": "http://cam/", "type": "snapshot"},
        {"url": "http://cam/big.jpg", "type": "snapshot_full"},
    ]
    assert roi_snapshot.full_res_url("http://cam/", streams) == "http://cam/big.jpg"


def test_full_res_url_existing_query_appends():
    assert roi_snapshot.full_res_url("http://cam/snap?x=1", []) == "http://cam/snap?x=1&full=1"


def test_full_res_url_none_source():
    assert roi_snapshot.full_res_url(None, []) is None


# ---------------------------------------------------------------------------
# scale_box
# ---------------------------------------------------------------------------


def test_scale_box_doubles_for_full_res():
    # The live eInk ROI: warm 2328x1748 -> sensor 4656x3496 is exactly 2.0x
    box = roi_snapshot.scale_box(1571, 1055, 620, 653, 2328, 1748, 4656, 3496)
    assert box == (3142, 2110, 1240, 1306)


def test_scale_box_ref_none_is_identity():
    assert roi_snapshot.scale_box(10, 20, 30, 40, None, None, 1000, 1000) == (10, 20, 30, 40)


def test_scale_box_clamps_to_bounds():
    # A box scaled past the frame edge is clamped to stay inside.
    box = roi_snapshot.scale_box(900, 900, 200, 200, 1000, 1000, 1000, 1000)
    x, y, w, h = box
    assert x + w <= 1000 and y + h <= 1000


def test_scale_box_pad_grows_box():
    base = roi_snapshot.scale_box(100, 100, 100, 100, 1000, 1000, 1000, 1000)
    padded = roi_snapshot.scale_box(100, 100, 100, 100, 1000, 1000, 1000, 1000, pad=0.1)
    assert padded[2] > base[2] and padded[3] > base[3]


# ---------------------------------------------------------------------------
# crop_to_jpeg (needs cv2)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# normalize_roi / center_box
# ---------------------------------------------------------------------------


def test_normalize_roi_basic():
    assert roi_snapshot.normalize_roi(100, 200, 400, 300, 1000, 1000) == (0.1, 0.2, 0.4, 0.3)


def test_normalize_roi_missing_frame_returns_none():
    # Legacy ROIs without a recorded reference frame can't be normalized safely.
    assert roi_snapshot.normalize_roi(10, 10, 20, 20, None, None) is None
    assert roi_snapshot.normalize_roi(10, 10, 20, 20, 0, 100) is None


def test_normalize_roi_clamps_to_frame():
    # A box that runs past the right/bottom edge is clamped to stay in [0,1].
    nx, ny, nw, nh = roi_snapshot.normalize_roi(900, 900, 400, 400, 1000, 1000)
    assert nx + nw <= 1.0 and ny + nh <= 1.0


def test_center_box_centres_and_shrinks():
    bx, by, bw, bh = roi_snapshot.center_box((0.1, 0.2, 0.4, 0.3), size=0.2)
    # smaller than the source box
    assert bw == pytest.approx(0.08) and bh == pytest.approx(0.06)
    # same centre as the source box
    assert bx + bw / 2 == pytest.approx(0.3)
    assert by + bh / 2 == pytest.approx(0.35)


def test_crop_to_jpeg_scales_and_crops():
    cv2 = pytest.importorskip("cv2")
    import numpy as np

    # 200x100 frame; ROI defined on a 100x50 reference frame -> 2x scale.
    frame = np.full((100, 200, 3), 255, dtype=np.uint8)
    _, enc = cv2.imencode(".jpg", frame)
    out = roi_snapshot.crop_to_jpeg(enc.tobytes(), x=10, y=10, w=20, h=15, ref_w=100, ref_h=50)
    assert out is not None
    dec = cv2.imdecode(np.frombuffer(out, np.uint8), cv2.IMREAD_COLOR)
    h, w = dec.shape[:2]
    assert (w, h) == (40, 30)  # 20x15 scaled by 2.0


def test_capture_display_logs_applied_exposure_headers():
    import httpx

    from hil_controller.adapters.bench_stages import _camera_exposure_log_line

    hdrs = httpx.Headers(
        {"X-Exposure-Us": "31995", "X-Analogue-Gain": "3.000", "X-Manual-Exposure-Verified": "true"}
    )
    line = _camera_exposure_log_line(hdrs, 32000, 3.0)
    assert "WARNING" not in line
    assert "exposure_us=31995" in line and "verified=true" in line


def test_capture_display_warns_when_camera_headers_missing():
    import httpx

    from hil_controller.adapters.bench_stages import _camera_exposure_log_line

    line = _camera_exposure_log_line(httpx.Headers({}), 32000, 3.0)
    assert "WARNING" in line and "redeploy" in line
    assert "backend cannot take manual full-res stills" in line  # names both causes
    partial = httpx.Headers({"X-Exposure-Us": "250000"})  # no verified header
    assert "WARNING" in _camera_exposure_log_line(partial, 32000, 3.0)


def test_capture_display_warns_when_exposure_not_verified():
    import httpx

    from hil_controller.adapters.bench_stages import _camera_exposure_log_line

    hdrs = httpx.Headers(
        {
            "X-Exposure-Us": "31995",
            "X-Analogue-Gain": "3.000",
            "X-Manual-Exposure-Verified": "false",
        }
    )
    line = _camera_exposure_log_line(hdrs, 32000, 3.0)
    assert "WARNING" in line and "X-Manual-Exposure-Verified=false" in line
    hdrs = httpx.Headers({"X-Exposure-Us": "31995", "X-Manual-Exposure-Verified": "TRUE"})
    assert "WARNING" not in _camera_exposure_log_line(hdrs, 32000, 3.0)
