"""Tests for the camera and ROI management API."""

from __future__ import annotations

import json
import os

import pytest

TOKEN = "test-token-for-ci"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


async def _assign_camera(device_id: str, camera_id: str) -> None:
    """Point a device at a camera directly in the DB (the UI form doesn't expose it)."""
    import aiosqlite

    async with aiosqlite.connect(os.environ["HIL_DB_PATH"]) as db:
        await db.execute("UPDATE devices SET camera_id = ? WHERE id = ?", (camera_id, device_id))
        await db.commit()


async def _get_roi_row(device_id: str) -> dict | None:
    import aiosqlite

    async with aiosqlite.connect(os.environ["HIL_DB_PATH"]) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM camera_rois WHERE device_id = ?", (device_id,)) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _create_camera(client, cam_id: str = "test-cam-01", url: str = "http://cam/shot.jpg"):
    from urllib.parse import urlencode

    body = urlencode(
        [
            ("id", cam_id),
            ("model", "Test Cam"),
            ("stream_url", url),
            ("stream_type", "snapshot"),
            ("pool", "public"),
            ("status", "available"),
        ]
    )
    r = await client.post(
        "/ui/cameras",
        content=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        cookies={"hil_token": TOKEN},
    )
    assert r.status_code == 200, f"create_camera failed: {r.text}"
    return cam_id


async def _create_host_and_device(client, host_id="cam-host-01", device_id="cam-dev-01"):
    await client.post(
        "/ui/hosts",
        data={
            "id": host_id,
            "role": "microcontroller-fleet",
            "addr": "10.0.9.1",
            "transport": "ssh",
            "ssh_user": "pi",
            "status": "available",
        },
        cookies={"hil_token": TOKEN},
    )
    await client.post(
        "/ui/devices",
        data={
            "id": device_id,
            "host_id": host_id,
            "kind": "microcontroller",
            "model": "esp32-s3",
            "pool": "public",
            "status": "available",
        },
        cookies={"hil_token": TOKEN},
    )
    return device_id


# ---------------------------------------------------------------------------
# Camera list / detail
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_cameras_empty(authed_client):
    r = await authed_client.get("/v1/cameras")
    assert r.status_code == 200
    assert r.json() == []


@pytest.mark.asyncio
async def test_list_cameras_after_create(client):
    await _create_camera(client, "list-cam-01")
    r = await client.get("/v1/cameras", headers=AUTH)
    assert r.status_code == 200
    ids = [c["id"] for c in r.json()]
    assert "list-cam-01" in ids


@pytest.mark.asyncio
async def test_get_camera_detail(client):
    await _create_camera(client, "detail-cam-01", "http://192.168.1.100/shot.jpg")
    r = await client.get("/v1/cameras/detail-cam-01", headers=AUTH)
    assert r.status_code == 200
    data = r.json()
    assert data["id"] == "detail-cam-01"
    assert data["source"] == "http://192.168.1.100/shot.jpg"
    assert len(data["streams"]) == 1


@pytest.mark.asyncio
async def test_get_camera_not_found(authed_client):
    r = await authed_client.get("/v1/cameras/nonexistent")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# ROI management
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_roi_no_camera_assigned(client):
    """Device exists but has no camera_id → 422."""
    device_id = await _create_host_and_device(client, "roi-host-01", "roi-dev-01")
    r = await client.put(
        f"/v1/devices/{device_id}/camera/roi",
        json={"x": 10, "y": 20, "w": 100, "h": 80},
        headers=AUTH,
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_set_roi_device_not_found(authed_client):
    r = await authed_client.put(
        "/v1/devices/nonexistent-device/camera/roi",
        json={"x": 0, "y": 0, "w": 100, "h": 100},
    )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_delete_roi_is_idempotent(client):
    """DELETE /roi on a device with no ROI should still return 200."""
    await _create_host_and_device(client, "del-roi-host", "del-roi-dev")
    r = await client.delete("/v1/devices/del-roi-dev/camera/roi", headers=AUTH)
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_get_device_camera_not_found(authed_client):
    r = await authed_client.get("/v1/devices/no-such-device/camera")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_get_device_camera_no_assignment(client):
    await _create_host_and_device(client, "gcam-host", "gcam-dev")
    r = await client.get("/v1/devices/gcam-dev/camera", headers=AUTH)
    assert r.status_code == 200
    data = r.json()
    assert data["camera_id"] is None
    assert data["roi"] is None


# ---------------------------------------------------------------------------
# Cameras API requires auth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_roi_with_explicit_frame_dims(client):
    """PUT roi with frame_width/height stores + echoes the reference frame."""
    await _create_camera(client, "fr-cam-01")
    await _create_host_and_device(client, "fr-host-01", "fr-dev-01")
    await _assign_camera("fr-dev-01", "fr-cam-01")

    r = await client.put(
        "/v1/devices/fr-dev-01/camera/roi",
        json={"x": 1571, "y": 1055, "w": 620, "h": 653, "frame_width": 2328, "frame_height": 1748},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["roi_frame_width"] == 2328 and data["roi_frame_height"] == 1748

    # persisted + surfaced through GET device camera
    row = await _get_roi_row("fr-dev-01")
    assert row["roi_frame_width"] == 2328 and row["roi_frame_height"] == 1748
    g = await client.get("/v1/devices/fr-dev-01/camera", headers=AUTH)
    assert g.json()["roi"]["roi_frame_width"] == 2328


@pytest.mark.asyncio
async def test_set_roi_autodetects_frame_dims(client, monkeypatch):
    """Without frame_width/height the endpoint detects them from a live snapshot."""
    from hil_controller.adapters.camera import roi_snapshot
    from hil_controller.api import cameras as cam_api

    async def _fake_fetch(url):  # noqa: ANN001
        return b"fake-jpeg"

    monkeypatch.setattr(cam_api, "_fetch_frame", _fake_fetch)
    monkeypatch.setattr(roi_snapshot, "decode_dims", lambda b: (2328, 1748))

    await _create_camera(client, "ad-cam-01", "http://cam/shot.jpg")
    await _create_host_and_device(client, "ad-host-01", "ad-dev-01")
    await _assign_camera("ad-dev-01", "ad-cam-01")

    r = await client.put(
        "/v1/devices/ad-dev-01/camera/roi",
        json={"x": 10, "y": 20, "w": 100, "h": 80},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    assert r.json()["roi_frame_width"] == 2328


async def _warm_snapshot_crop_size(client, monkeypatch, tag, roi, frame_wh):
    """Store ``roi`` for a device, serve a ``frame_wh`` warm frame, return the crop size."""
    cv2 = pytest.importorskip("cv2")
    import numpy as np

    from hil_controller.api import cameras as cam_api

    fw, fh = frame_wh
    _, enc = cv2.imencode(".jpg", np.full((fh, fw, 3), 200, dtype=np.uint8))

    async def _fake_fetch(url):  # noqa: ANN001
        return enc.tobytes()

    monkeypatch.setattr(cam_api, "_fetch_frame", _fake_fetch)
    await _create_camera(client, f"{tag}-cam", "http://cam/shot.jpg")
    await _create_host_and_device(client, f"{tag}-host", f"{tag}-dev")
    await _assign_camera(f"{tag}-dev", f"{tag}-cam")
    r = await client.put(f"/v1/devices/{tag}-dev/camera/roi", json=roi, headers=AUTH)
    assert r.status_code == 200, r.text
    r = await client.get(f"/v1/devices/{tag}-dev/camera/snapshot?res=warm", headers=AUTH)
    assert r.status_code == 200, r.text
    out = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
    h, w = out.shape[:2]
    return w, h


@pytest.mark.asyncio
async def test_warm_snapshot_scales_roi_drawn_on_full_res_frame(client, monkeypatch):
    """res=warm must scale an ROI calibrated on a bigger (full-res) frame."""
    roi = {"x": 100, "y": 60, "w": 80, "h": 40, "frame_width": 400, "frame_height": 200}
    assert await _warm_snapshot_crop_size(client, monkeypatch, "ws1", roi, (200, 100)) == (
        40,
        20,
    )


@pytest.mark.asyncio
async def test_warm_snapshot_matching_frame_is_unscaled(client, monkeypatch):
    roi = {"x": 10, "y": 10, "w": 50, "h": 30, "frame_width": 200, "frame_height": 100}
    assert await _warm_snapshot_crop_size(client, monkeypatch, "ws2", roi, (200, 100)) == (50, 30)


@pytest.mark.asyncio
async def test_web_ui_warm_crop_scales_roi_like_the_api(client, monkeypatch):
    """The /ui snapshot proxy (device form "Crop to ROI") must scale warm crops too."""
    cv2 = pytest.importorskip("cv2")
    import httpx
    import numpy as np

    _, enc = cv2.imencode(".jpg", np.full((100, 200, 3), 200, dtype=np.uint8))
    real_get = httpx.AsyncClient.get

    async def _fake_get(self, url, *args, **kwargs):  # noqa: ANN001
        if str(url).startswith("http://cam/"):
            return httpx.Response(200, content=enc.tobytes(), request=httpx.Request("GET", url))
        return await real_get(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)
    await _create_camera(client, "wu1-cam", "http://cam/shot.jpg")
    await _create_host_and_device(client, "wu1-host", "wu1-dev")
    await _assign_camera("wu1-dev", "wu1-cam")
    roi = {"x": 100, "y": 60, "w": 80, "h": 40, "frame_width": 400, "frame_height": 200}
    r = await client.put("/v1/devices/wu1-dev/camera/roi", json=roi, headers=AUTH)
    assert r.status_code == 200, r.text
    r = await client.get("/ui/devices/wu1-dev/snapshot?crop=1", cookies={"hil_token": TOKEN})
    assert r.status_code == 200, r.text
    out = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
    h, w = out.shape[:2]
    assert (w, h) == (40, 20)


# ---------------------------------------------------------------------------
# ROI-based focus
# ---------------------------------------------------------------------------

# Closed local port: the best-effort push fails instantly (connection refused)
# so the endpoint still returns its computed directive, without real hardware.
_DEAD_CAM_URL = "http://127.0.0.1:9/shot.jpg"


@pytest.mark.asyncio
async def test_focus_device_not_found(authed_client):
    r = await authed_client.post("/v1/devices/nope/camera/focus", json={"mode": "auto"})
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_focus_no_camera_assigned(client):
    await _create_host_and_device(client, "foc-host-0", "foc-dev-0")
    r = await client.post("/v1/devices/foc-dev-0/camera/focus", json={"mode": "auto"}, headers=AUTH)
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_focus_invalid_mode(client):
    await _create_camera(client, "foc-cam-1", _DEAD_CAM_URL)
    await _create_host_and_device(client, "foc-host-1", "foc-dev-1")
    await _assign_camera("foc-dev-1", "foc-cam-1")
    r = await client.post(
        "/v1/devices/foc-dev-1/camera/focus", json={"mode": "sideways"}, headers=AUTH
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_focus_region_without_roi_is_422(client):
    await _create_camera(client, "foc-cam-2", _DEAD_CAM_URL)
    await _create_host_and_device(client, "foc-host-2", "foc-dev-2")
    await _assign_camera("foc-dev-2", "foc-cam-2")
    r = await client.post(
        "/v1/devices/foc-dev-2/camera/focus", json={"mode": "region"}, headers=AUTH
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_focus_region_with_roi_returns_window_directive(client):
    await _create_camera(client, "foc-cam-3", _DEAD_CAM_URL)
    await _create_host_and_device(client, "foc-host-3", "foc-dev-3")
    await _assign_camera("foc-dev-3", "foc-cam-3")
    await client.put(
        "/v1/devices/foc-dev-3/camera/roi",
        json={"x": 100, "y": 200, "w": 400, "h": 300, "frame_width": 1000, "frame_height": 1000},
        headers=AUTH,
    )
    r = await client.post(
        "/v1/devices/foc-dev-3/camera/focus", json={"mode": "region"}, headers=AUTH
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["kind"] == "ip-webcam"  # …/shot.jpg auto-detected
    assert data["directive"]["mode"] == "window"
    assert data["directive"]["target_device"] == "foc-dev-3"
    assert data["directive"]["window"] == [0.1, 0.2, 0.4, 0.3]


@pytest.mark.asyncio
async def test_focus_auto_without_roi_ok(client):
    await _create_camera(client, "foc-cam-4", _DEAD_CAM_URL)
    await _create_host_and_device(client, "foc-host-4", "foc-dev-4")
    await _assign_camera("foc-dev-4", "foc-cam-4")
    r = await client.post("/v1/devices/foc-dev-4/camera/focus", json={"mode": "auto"}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert r.json()["directive"]["mode"] == "auto"


@pytest.mark.asyncio
async def test_get_focus_reports_kind_and_directive(client):
    await _create_camera(client, "foc-cam-5", _DEAD_CAM_URL)
    await _create_host_and_device(client, "foc-host-5", "foc-dev-5")
    await _assign_camera("foc-dev-5", "foc-cam-5")
    r = await client.get("/v1/devices/foc-dev-5/camera/focus", headers=AUTH)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["kind"] == "ip-webcam"
    assert data["supports_window"] is False
    # manual_focus units/range are surfaced so the UI labels the field correctly.
    assert data["focus_units"] == "distance"
    assert data["focus_range"] == [0.0, 10.0]
    assert data["directive"]["mode"] == "auto"  # nothing active → auto


@pytest.mark.asyncio
async def test_camera_kind_column_surfaced(client):
    await _create_camera(client, "kind-cam-1", "http://127.0.0.1:8080/")
    r = await client.get("/v1/cameras/kind-cam-1", headers=AUTH)
    assert r.status_code == 200
    # kind is exposed (None here → auto-detected by the focus driver layer).
    assert "kind" in r.json()


@pytest.mark.asyncio
async def test_camera_rois_has_frame_columns(client):
    """Migration added roi_frame_width/height to camera_rois."""
    import aiosqlite

    await client.get("/v1/cameras", headers=AUTH)  # ensure app/db initialised
    async with aiosqlite.connect(os.environ["HIL_DB_PATH"]) as db:
        async with db.execute("PRAGMA table_info(camera_rois)") as cur:
            cols = {r[1] for r in await cur.fetchall()}
    assert {"roi_frame_width", "roi_frame_height"} <= cols


@pytest.mark.asyncio
async def test_cameras_list_requires_auth(client):
    r = await client.get("/v1/cameras")
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_camera_snapshot_requires_auth(client):
    r = await client.get("/v1/cameras/any/snapshot")
    assert r.status_code == 401
